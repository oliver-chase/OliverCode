import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import check_report
import findings
import findings_report
import findings_stories

sys.path.insert(0, str(findings_stories.BACKLOG_SKILL / "scripts"))
import check_story_format  # noqa: E402


def fake_run(calls, issues=(), style=""):
    """Stands in for findings.run: records each command, answers gh issue list with `issues`, files as issue 100+n,
    and answers `cut_measure.py --style` with `style` (one `style\\t...` row per line)."""
    def run(args, cwd=None, input=None):
        calls.append(args)
        out = ""
        if "cut_measure.py" in " ".join(args) and "--style" in args:
            out = style
        elif "cut_measure.py" in " ".join(args):  # an unflagged test row and a commit row: test necessity still gets its clean row
            out = "test\tt.py\t9\t1\t0\t0\t0\t3\ncommit\tabc\t1\n"
        elif "sweep.py" in " ".join(args):  # debt only: over-engineering still gets its clean row
            out = "debt:\ndebt        a.py:1  shortcut: x\n"
        elif args[:2] == ["gh", "issue"]:
            out = json.dumps(list(issues))
        elif args[0] == "gh" and "POST" in args and not any("sub_issues" in a for a in args):
            out = f"{100 + len(calls)} {1000 + len(calls)}\n"
        return subprocess.CompletedProcess(args, 0, out, "")
    return run


def item(**kw):
    base = {"lens": "Accuracy", "priority": "P1", "where": "a.py:1", "defect": "wrong count",
            "evidence": "wc -l a.py", "fix": "correct it"}
    base.update(kw)
    return base


def confirm(led, fid, priority="P1"):
    findings.verdict(led, "lead", fid, "fresh-reader", "confirmed", priority)


def batch_link_run(links, base):
    def run(args, cwd=None, input=None):
        if "batch_project.py" in " ".join(args):
            return subprocess.CompletedProcess(args, 1, "", "board refused")
        if any("sub_issues" in a for a in args):
            links.append(args)
            code = 1 if len(links) == 2 else 0
            return subprocess.CompletedProcess(args, code, "", "link refused")
        return base(args, cwd, input)
    return run


def story_check_run(checks, posted, guards, open_stories, base):
    def run(args, cwd=None, input=None):
        if "repo_name_guard.py" in " ".join(args):
            guards.append(args)
        if "check_story_format.py" in " ".join(args):
            text = Path(args[2]).read_text(encoding="utf-8")
            fmt = check_story_format.check_body(text, line_numbers=True, files=True,
                                                 fit=True, title=args[4], new=True)
            problems = fmt + check_story_format.overlap_problems(text, open_stories)
            checks.append(problems)
            out = "".join(f"MISSING {part}. Fix: {fix}\n" for part, fix in problems)
            code = 1 if problems else 0
            return subprocess.CompletedProcess(args, code, out, "")
        for a in args:
            if a.startswith("body=@"):
                posted.append(Path(a[len("body=@"):]).read_text(encoding="utf-8"))
        return base(args, cwd, input)
    return run


def epic_run(epics, comments, links, stories_text, base):
    def run(args, cwd=None, input=None):
        if args == ["gh", "api", "repos/acme/widgets/issues/1"]:
            data = {"title": "Audit", "body": "Goal: fix it",
                    "sub_issues_summary": {"total": 100}}
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")
        if "title=Audit (part 2)" in args:
            epics.append(args)
            return subprocess.CompletedProcess(args, 0, "500\n", "")
        if any(a.endswith("/issues/1/comments") for a in args):
            comments.append(args)
        if any("sub_issues" in a for a in args):
            links.append(args)
        for a in args:
            if a.startswith("body=@"):
                path = Path(a[len("body=@"):])
                stories_text.append(path.read_text(encoding="utf-8"))
        return base(args, cwd, input)
    return run


def scripts_print_run(base):
    def run(args, cwd=None, input=None):
        if "sweep.py" in " ".join(args):
            return subprocess.CompletedProcess(args, 0, "orphan  a.py:1  unused\n", "")
        if "cut_measure.py" in " ".join(args):
            return subprocess.CompletedProcess(args, 0, "test\tt.py\t9\t1\t2\t0\t0\t3\n", "")
        return base(args, cwd, input)
    return run


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "audits" / "owner__repo" / "AUDIT-FINDINGS.json")
        self.led = findings.start(self.path, "repo", "lead", ["skills", "scripts"])

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = findings.main(["findings.py", self.path, *args])
        return code, out.getvalue()

    def assertRefused(self, fn, *args):
        with self.assertRaises(findings.Refused):
            fn(*args)

    def cross_all(self):
        for c in self.led["chunks"]:
            findings.done(self.led, c)
        return findings.cross(self.led, "lead")


class OneLedger(Base):
    def test_every_chunk_writes_one_ledger_with_one_numbering(self):
        self.assertEqual(self.run_cli("add", "--chunk", "skills", "--lens", "Voice", "--priority", "P2",
                                      "--where", "s.md:3", "--defect", "fragment", "--evidence", "line 3",
                                      "--fix", "rewrite")[1].strip(), "F1")
        src = Path(self.tmp.name) / "chunk.json"
        src.write_text(json.dumps([item(), item(where="b.py:2", defect="other")]))
        self.assertEqual(self.run_cli("add", "--chunk", "scripts", "--from", str(src))[1].split(), ["F2", "F3"])
        led = findings.load(self.path)
        self.assertEqual([f["id"] for f in led["findings"]], ["F1", "F2", "F3"])

    def test_second_start_is_refused(self):
        self.assertRefused(findings.start, self.path, "repo", "other", ["x"])

    def test_off_scale_priority_unknown_lens_and_missing_field_are_refused(self):
        for bad in (item(priority="high"), item(lens="style"), item(fix="")):
            self.assertRefused(findings.add, self.led, "skills", bad)
        self.assertRefused(findings.add, self.led, "nowhere", item())


class OneCoordinator(Base):
    def test_only_the_coordinator_crosses_files_and_reports(self):
        findings.add(self.led, "skills", item())
        for c in self.led["chunks"]:
            findings.done(self.led, c)
        self.assertRefused(findings.cross, self.led, "chunk-session")
        findings.cross(self.led, "lead")
        self.assertRefused(findings.file_issue, self.led, "chunk-session", "F1", 900)
        confirm(self.led, "F1")
        findings.file_issue(self.led, "lead", "F1", "#900")
        self.assertRefused(findings_report.report, self.led, "chunk-session")

    def test_filing_waits_for_the_cross_pass(self):
        findings.add(self.led, "skills", item())
        self.assertRefused(findings.file_issue, self.led, "lead", "F1", 900)

    def test_cross_waits_only_for_a_chunk_already_holding_a_finding(self):
        path = str(Path(self.tmp.name) / "three.json")
        led = findings.start(path, "repo", "lead", ["skills", "scripts", "later"])
        findings.add(led, "skills", item())
        findings.add(led, "scripts", item(where="b.py:2", defect="other"))
        findings.done(led, "skills")
        self.assertRefused(findings.cross, led, "lead")  # scripts holds a finding and is not done
        findings.done(led, "scripts")
        findings.cross(led, "lead")  # later holds no finding yet, so an unread batch does not block


class CrossPass(Base):
    def test_duplicates_across_chunks_merge_and_keep_the_higher_priority(self):
        findings.add(self.led, "skills", item(priority="P2", defect="Wrong count."))
        findings.add(self.led, "scripts", item(priority="P0", where="z.py:9", defect="wrong count"))
        findings.add(self.led, "scripts", item(where="b.py:2", defect="other"))
        merges, _ = self.cross_all()
        self.assertEqual(merges, [("F2", "F1")])
        f1 = self.led["findings"][0]
        self.assertEqual((f1["priority"], f1["chunks"], f1["where"]), ("P0", ["scripts", "skills"], ["a.py:1", "z.py:9"]))
        confirm(self.led, "F1")
        self.assertEqual(findings.file_issue(self.led, "lead", "F2", 901), "F1")
        self.assertRefused(findings.add, self.led, "skills", item(defect="late"))

    def test_a_rule_broken_in_two_chunks_becomes_one_finding_and_single_chunk_rules_are_checked(self):
        findings.add(self.led, "skills", item(rule="no contrast framing", defect="contrast in s.md"))
        findings.add(self.led, "scripts", item(rule="No contrast framing", where="c.py:4", defect="contrast in c.py"))
        findings.add(self.led, "skills", item(rule="one home", where="d.md:1", defect="two homes"))
        merges, checks = self.cross_all()
        self.assertEqual(merges, [("F2", "F1")])
        self.assertEqual(len(self.led["findings"]), 2)
        self.assertEqual(checks, ['check rule "one home" (F3, found in skills) in scripts'])


class MergeKeepsText(Base):
    def test_two_findings_on_one_line_keep_both_defects_fixes_and_the_higher_priority(self):
        findings.add(self.led, "skills", item(priority="P1", where="a.py:5", defect="drops text", evidence="e1", fix="fix one"))
        findings.add(self.led, "scripts", item(priority="P0", where="a.py:5", defect="wrong id", evidence="e2", fix="fix two"))
        self.cross_all()
        (row,) = self.led["findings"]
        self.assertEqual("P0", row["priority"])
        for text in ("drops text", "wrong id", "e1", "e2", "fix one", "fix two"):
            self.assertIn(text, " ".join((row["defect"], row["evidence"], row["fix"])))


class OneReport(Base):
    def test_report_is_one_priority_order_that_passes_the_report_check(self):
        findings.add(self.led, "skills", item(priority="P2", lens="Voice", defect="fragment"))
        findings.add(self.led, "scripts", item(priority="P0", where="k.py:1", defect="leak | a\nb"))
        self.cross_all()
        self.assertRefused(findings_report.report, self.led, "lead")
        confirm(self.led, "F1", "P2")
        confirm(self.led, "F2", "P0")
        findings.file_issue(self.led, "lead", "F1", 910)
        findings.file_issue(self.led, "lead", "F2", 911)
        table = findings_report.report(self.led, "lead")
        rows = table.splitlines()[2:]
        self.assertIn("| P0 | F2 |", rows[0])
        self.assertIn("| P2 | F1 |", rows[1])
        self.assertNotIn("skills", table)
        self.assertIn("| leak \\| a b |", table)
        body = "\n".join(l.strip("| ").split("|")[0] for l in rows)
        for rx in check_report.LENSES.values():
            self.assertRegex(body, "(?i)" + rx)
        self.assertEqual(check_report.rows_without_issue(table.splitlines()), [])

    def test_brief_states_the_repeat_rule_owner_held_kinds_reading_only_rule_and_filed_list(self):
        target = Path(self.tmp.name) / "repo"
        (target / "docs").mkdir(parents=True)
        config = target / "docs" / "backlog-config.json"
        config.write_text(json.dumps({"ownerHeld": ["release", "deleting"]}), encoding="utf-8")
        self.led["target"] = str(target)
        findings.add(self.led, "skills", item())
        findings.add(self.led, "scripts", item(where="k.py:1", defect="leak"))
        self.cross_all()
        confirm(self.led, "F1")
        findings.verdict(self.led, "lead", "F2", "fresh-reader", "unproven", blocker="no run")
        findings.file_issue(self.led, "lead", "F1", 910)
        findings.save(self.path, self.led)
        code, out = self.run_cli("report", "--brief", "--session", "lead", "--epic", "2561")
        self.assertEqual(code, 0)
        self.assertIn("filed under epic #2561 (issues #910 to #910)", out)
        self.assertIn("Owner-held kinds: release, deleting", out)
        self.assertIn("reading alone is unproven", out)
        self.assertIn("- F1 filed #910: wrong count", out)
        self.assertIn("- F2 not filed, unproven: leak", out)


class Verdicts(Base):
    def crossed(self, n=1):
        for i in range(n):
            findings.add(self.led, "skills", item(where=f"a.py:{i}", defect=f"d{i}"))
        self.cross_all()

    def test_an_unjudged_or_unconfirmed_finding_is_not_filed_or_reported(self):
        self.crossed()
        self.assertRefused(findings.file_issue, self.led, "lead", "F1", 900)
        self.assertRefused(findings_report.report, self.led, "lead")

    def test_the_writer_of_a_finding_cannot_judge_it(self):
        findings.add(self.led, "skills", item(author="ann"))
        self.crossed()
        for reader in ("skills", "ann"):  # the chunk that wrote it, and the author named on it
            with self.subTest(reader=reader), self.assertRaises(findings.Refused):
                findings.verdict(self.led, "lead", "F1", reader, "confirmed", "P1")

    def test_unproven_names_its_blocker_carries_no_priority_and_is_reported_unfiled(self):
        self.crossed()
        self.assertRefused(findings.verdict, self.led, "lead", "F1", "reader", "unproven")
        findings.verdict(self.led, "lead", "F1", "reader", "unproven", blocker="needs the prod log")
        self.assertIsNone(self.led["findings"][0]["priority"])
        self.assertRefused(findings.file_issue, self.led, "lead", "F1", 900)
        table = findings_report.report(self.led, "lead")
        self.assertIn("Unproven, no priority", table)
        self.assertIn("needs the prod log", table)
        self.assertEqual(check_report.rows_without_issue(table.splitlines()), [])

    def test_a_rejected_finding_leaves_the_report(self):
        self.crossed(2)
        findings.verdict(self.led, "lead", "F1", "reader", "rejected")
        confirm(self.led, "F2")
        findings.file_issue(self.led, "lead", "F2", 901)
        self.assertNotIn("F1", findings_report.report(self.led, "lead"))

    def test_a_confirmed_finding_needs_a_priority_and_a_known_status(self):
        self.crossed()
        for status, prio in (("confirmed", ""), ("maybe", "P1")):
            self.assertRefused(findings.verdict, self.led, "lead", "F1", "reader", status, prio)
        kept = "tests/test_a.py::T::test_keep"
        row = self.led["findings"][0]
        other = "tests/test_a.py::T::test_other"
        row.update(lens="test necessity", fix=f"cut tests/test_a.py::T::test_dup, kept {kept}; "
                                              f"cut tests/test_a.py::T::test_two, kept {other}")
        confirmed = (self.led, "lead", "F1", "reader", "confirmed", "P2")
        self.assertRefused(findings.verdict, *confirmed)
        self.assertRefused(findings.verdict, *confirmed, "", f"{kept} failed")
        findings.verdict(*confirmed, evidence=f"removed the guarded lines; {kept}, {other} failed")


def fnd(fid, where, prio="P2"):
    return {"id": fid, "where": [where], "priority": prio, "lens": "accuracy", "defect": "defect " + fid,
            "evidence": "ran " + fid, "fix": "fix " + fid, "verdict": {"status": "confirmed"}, "issue": None}


class Pipeline(Base):
    def setUp(self):
        super().setUp()
        self.target = Path(self.tmp.name) / "repo"
        (self.target / "docs").mkdir(parents=True)
        (self.target / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "acme", "repoName": "widgets"}))
        self.led["target"] = str(self.target)
        findings.save(self.path, self.led)

    def judged(self, *wheres):
        """Findings added, crossed and confirmed, so the story and report steps have their input."""
        for w in wheres:
            findings.add(self.led, "skills", item(where=w, defect="defect " + w))
        self.cross_all()
        for f in self.led["findings"]:
            confirm(self.led, f["id"])
        findings.save(self.path, self.led)

    def test_verdicts_load_confirmed_lines_and_remember_the_rejected_claim(self):
        for c in self.led["chunks"]:
            findings.done(self.led, c)
        self.led["chunks"]["B1"] = {"done": False}  # still running until its verdict lines close it
        self.led["chunks"]["B2"] = {"done": False}  # a later batch, named ahead but not read yet
        findings.save(self.path, self.led)
        src = Path(self.tmp.name) / "verdicts.txt"
        src.write_text("B1-R1 | confirmed | P1 | ran the count | fix the count\nB1-R2 | rejected | P2 | ran it | leave it\n"
                       "B1-R3 | confirmed | P2 | ran the path | move it\n")
        claims = Path(self.tmp.name) / "claims"
        claims.mkdir()
        (claims / "B1-R1.txt").write_text("- **B1-R1** Accuracy, suspected. `a.py:1` counts wrong.\n")
        (claims / "B1-R2.txt").write_text("- **B1-R2** Accuracy, suspected. `b.py:2` is fine.\n")
        (claims / "B1-R3.txt").write_text("- **B1-R3** Self-containment, a.py reads a home path. `a.py:3` reads it.\n")
        (claims / "B1-R4.txt").write_text("- **B1-R4** Accuracy, suspected. `d.py:4` counts wrong.\n")
        src.write_text(src.read_text() + "B1-R4 | unproven | - | needs the prod log | probe it\n")
        calls = []
        with mock.patch.object(findings, "run", fake_run(calls)):
            code, out = self.run_cli("verdicts", "--from", str(src), "--claims", str(claims), "--session", "lead")
        led = findings.load(self.path)
        self.assertEqual(code, 0, out)
        self.assertEqual([(f["lens"], f["priority"], f["verdict"]["status"], f["claim"]) for f in led["findings"]],
                         [("accuracy", "P1", "confirmed", "B1-R1"), ("self-containment", "P2", "confirmed", "B1-R3"),
                          ("accuracy", None, "unproven", "B1-R4")])
        rejects = [c for c in calls if "--reject" in c]
        self.assertEqual(len(rejects), 1)
        self.assertIn("b.py", rejects[0])
        (claims / "B2-R1.txt").write_text(
            "- **B2-R1** Accuracy, suspected. `d.py:4` counts wrong.\n")
        src.write_text("B2-R1 | confirmed | P2 | ran the count | fix it\n")
        with mock.patch.object(findings, "run", fake_run([])):
            code, out = self.run_cli("verdicts", "--from", str(src), "--claims", str(claims), "--session", "lead")
        # A later same-lens claim citing d.py:4 merges into the earlier unproven B1-R4 without
        # findings.py's _absorb raising on min(None, "P2") (F185).
        self.assertEqual(code, 0, out)
        merged = findings.load(self.path)["findings"]
        self.assertEqual(len(merged), 3)
        self.assertEqual(next(f for f in merged if f["claim"] == "B1-R4")["priority"], "P2")

    def test_group_is_one_story_per_folder_at_most_five_files_and_a_split_alone(self):
        two_folders = findings_stories.group(
            [fnd("F1", "skills/a.md:1"), fnd("F2", "scripts/b.py:2")])
        self.assertEqual(len(two_folders), 2)
        split = findings_stories.group([dict(fnd("F1", "skills/a.md:1"),
                                             fix="split a.md into two files"),
                                        fnd("F2", "skills/b.md:2"), fnd("F3", "skills/c.md:3")])
        self.assertEqual([[f["id"] for f in cur] for cur, _ in split], [["F1"], ["F2", "F3"]])
        six = findings_stories.group([fnd(f"F{i}", f"skills/f{i}.md:1") for i in range(1, 7)])
        self.assertEqual([len(files) for _, files in six], [5, 1])
        other_lens = findings_stories.group(
            [fnd("F1", "skills/a.md:1"), dict(fnd("F2", "skills/b.md:2"), lens="leftovers")])
        self.assertEqual(len(other_lens), 2)
        safety = findings_stories.group([dict(fnd("F1", "skills/a.md:1"), priority="P0")]
                                + [fnd(f"F{i}", "skills/a.md:1") for i in range(2, 7)])
        self.assertEqual([[f["id"] for f in cur] for cur, _ in safety],
                         [["F1"], ["F2", "F3", "F4", "F5", "F6"]])
        four = [fnd(f"F{i}", "skills/a.md:1") for i in range(1, 5)]
        self.assertIn("Size: M.", findings_stories.body(1, four, ["skills/a.md"]))
        text = findings_stories.body(
            1, [dict(fnd("F1", "skills/a.md:1"), defect="see <name> at Line 17")], ["skills/a.md"])
        self.assertIn("see name at line", text)
        self.assertIn("the open-story check", text)
        self.assertNotIn("closed stories", text)
        cut = dict(fnd("F1", "tests/test_a.py::test_dup"), lens="test necessity",
                   fix="cut tests/test_a.py::test_dup, kept tests/test_a.py::test_keep; "
                       "cut tests/test_a.py::test_two, kept tests/test_a.py::test_other")
        text = findings_stories.body(1, [cut], [findings._path(cut["where"][0])])
        removes = "Removes tests: tests/test_a.py::test_dup, tests/test_a.py::test_two\n"
        self.assertIn(removes + "Files area: tests/test_a.py\n", text)
        self.assertNotIn("Removes tests:", findings_stories.body(1, four, ["skills/a.md"]))

    def test_stories_dry_run_files_nothing_and_a_real_run_files_only_what_has_no_issue(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        calls = []
        with mock.patch.object(findings, "run", fake_run(calls)):
            code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("stories: 2 planned", out)
        self.assertFalse([c for c in calls if "POST" in c])
        calls = []
        with mock.patch.object(findings, "run", fake_run(calls)):
            code, out = self.run_cli("stories", "--epic", "1", "--session", "lead")
        self.assertEqual(code, 0, out)
        self.assertEqual(len([c for c in calls if c[0] == "gh" and c[4:5] == ["repos/acme/widgets/issues"]]), 2)
        self.assertTrue(any("batch_project.py" in " ".join(c) for c in calls))
        led = findings.load(self.path)
        self.assertTrue(all(f["issue"] for f in led["findings"]))
        calls = []
        with mock.patch.object(findings, "run", fake_run(calls)):
            code, out = self.run_cli("stories", "--epic", "1", "--session", "lead")
        self.assertEqual(code, 0, out)
        self.assertFalse([c for c in calls if "POST" in c])

    def test_style_groups_by_folder_and_measure_capped_at_five_and_skips_a_filed_pair(self):
        files = "\t".join(f"a/f{i}.py" for i in range(7))
        style = f"style\tfunction length\t9\t5\t{files}\nstyle\tcomment share\t50%\t10%\tb/g.py\n"
        with mock.patch.object(findings, "run", fake_run([], style=style)):
            groups = findings_stories.style_groups("repo", {"a/f0.py|function length": 101})
        self.assertEqual(sorted(len(g) for g in groups), [1, 1, 5])
        a_group = next(g for g in groups if g[0]["where"][0].startswith("a/"))
        self.assertIn("function length", a_group[0]["defect"])
        self.assertIn("9 against the limit 5", a_group[0]["defect"])

    def test_style_stories_files_one_story_per_breach_with_no_reader_or_verifier_and_skips_it_next_run(self):
        style = "style\tfunction length\t9\t5\ta/f.py\nstyle\tcomment share\t50%\t10%\tb/g.py\n"
        calls, bodies = [], []
        base = fake_run(calls, style=style)

        def run(args, cwd=None, input=None):  # read a posted story's body before its temp folder is cleaned up
            for a in args:
                if a.startswith("body=@"):
                    bodies.append(Path(a[len("body=@"):]).read_text())
            return base(args, cwd, input)

        with mock.patch.object(findings, "run", run):
            code, out = self.run_cli("style", "--epic", "1", "--session", "lead")
        self.assertEqual(code, 0, out)
        self.assertIn("style: 2 filed, 2 issues", out)
        led = findings.load(self.path)
        self.assertEqual(led["findings"], [])  # no reader or verifier: nothing lands in the findings ledger
        self.assertEqual(len(led["lean"]), 2)
        self.assertTrue(any("lean baseline" in b and "no reader or" in b for b in bodies))
        calls = []
        with mock.patch.object(findings, "run", fake_run(calls, style=style)):
            code, out = self.run_cli("style", "--epic", "1", "--session", "lead")
        self.assertEqual(code, 0, out)
        self.assertFalse([c for c in calls if "POST" in c])  # the same breaches are already filed

    def test_a_long_defect_becomes_a_title_cut_at_a_word(self):
        defect = "the count is wrong " * 8 + "so it reads the file once"
        findings.add(self.led, "skills", item(where="skills/a.md:1", defect=defect))
        self.cross_all()
        confirm(self.led, "F1")
        findings.save(self.path, self.led)
        with mock.patch.object(findings, "run", fake_run([])):
            code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", "--dry-run")
        title = next(l for l in out.splitlines() if " | " in l).split(" | ")[2]
        self.assertLessEqual(len(title), 80)
        self.assertTrue(defect.startswith(title) and defect[len(title)] == " ",
                        title)  # a whole word, not a cut mid-word

    def test_a_batch_failure_after_an_error_keeps_the_first_error(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        links = []
        with mock.patch.object(findings, "run", batch_link_run(links, fake_run([]))):
            code, out = self.run_cli("stories", "--epic", "1", "--session", "lead")
        self.assertEqual(code, 1)
        self.assertIn("not linked to #1", out)
        self.assertNotIn("board refused", out)

    def test_a_finding_on_an_open_stories_file_relates_to_it_and_a_new_file_is_created(self):
        (self.target / "skills").mkdir()
        (self.target / "skills" / "a.md").write_text("# a\n")
        self.judged("skills/a.md:1", "scripts/new.py:2")
        open_stories = {77: {"title": "Edit a.md", "body": "Files area: skills/a.md\n"}}
        checks, posted, guards = [], [], []
        run_fn = story_check_run(checks, posted, guards, open_stories, fake_run([]))
        with mock.patch.object(findings, "run", run_fn):
            code, out = self.run_cli("stories", "--epic", "1", "--session", "lead")
        self.assertEqual(code, 0, out)
        self.assertTrue(any("Open story #77" in part for c in checks for part, _ in c))
        self.assertEqual([g[-2:] for g in guards], [["--repo", "acme/widgets"]] * 2)
        skill = next(b for b in posted if "Files area: skills/a.md" in b)
        self.assertIn("Blocked by: none.", skill)
        self.assertIn("Related: #77 (Files area overlaps)", skill)
        self.assertIn("the open-story check at filing names #77", skill)
        new = next(b for b in posted if "Files area: scripts/new.py" in b)
        self.assertIn("Creates: scripts/new.py", new)
        self.assertIn("Blocked by: none.", new)

    def test_a_fix_names_a_new_file_in_text_that_does_not_exist(self):
        (self.target / "skills").mkdir()
        (self.target / "skills" / "a.md").write_text("# a\n")
        fix = "Move code to scripts/lib/new_part.py"
        findings.add(self.led, "skills",
                     item(where="skills/a.md:1", fix=fix, defect="move to new file"))
        for c in self.led["chunks"]:
            findings.done(self.led, c)
        findings.cross(self.led, "lead")
        for f in self.led["findings"]:
            confirm(self.led, f["id"])
        findings.save(self.path, self.led)
        checks, posted, guards = [], [], []
        run_fn = story_check_run(checks, posted, guards, {}, fake_run([]))
        with mock.patch.object(findings, "run", run_fn):
            code, out = self.run_cli("stories", "--epic", "1", "--session", "lead")
        self.assertEqual(code, 0, out)
        story = next(b for b in posted if "Files area:" in b)
        self.assertIn("Files area: skills/a.md, scripts/lib/new_part.py",
                      story)
        self.assertIn("Creates: scripts/lib/new_part.py", story)
        self.assertIn("Fit: no existing file fits scripts/lib/new_part.py, "
                      "so the fix adds that file.", story)

    def filed_report_prose(self):
        """Two findings filed as issues 900 and 901 and saved; returns the report's prose."""
        self.judged("skills/a.md:1", "scripts/b.py:2")
        self.led["findings"][0]["defect"] = "a | b\nc"
        for n, f in zip((900, 901), self.led["findings"]):
            findings.file_issue(self.led, "lead", f["id"], n)
        findings.save(self.path, self.led)
        keys = (*findings.PROSE, *check_report.LENSES)
        prose = {k: f"{k.capitalize()}: plain text for the owner." for k in keys}
        prose["read and unknown"] = ("Unknown: nothing; every file was read.\n"
                                     "Codified: none, every method was already in the skill.")
        return prose

    def test_a_full_epic_continues_under_one_part_2_epic_filed_once(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        epics, comments, links, stories_text = [], [], [], []
        run_fn = epic_run(epics, comments, links, stories_text, fake_run([]))
        with mock.patch.object(findings, "run", run_fn):
            code, out = self.run_cli("stories", "--epic", "1", "--session", "lead")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(epics), 1)
        self.assertTrue(any(a.startswith("body=Part 2 of #1, which holds") for a in epics[0]))
        self.assertEqual(len(comments), 1)
        self.assertIn("continue under #500.", comments[0][-1])
        self.assertEqual([c[4] for c in links], ["repos/acme/widgets/issues/500/sub_issues"] * 2)
        self.assertEqual(findings.load(self.path)["parts"], {"1": "500"})
        self.assertEqual(len(stories_text), 2)
        self.assertTrue(all("Epic: #500\n" in t for t in stories_text))

    def test_report_refuses_a_missing_prose_key(self):
        prose = self.filed_report_prose()
        partial = dict(prose)
        del partial["goal"], partial["accuracy"]
        prose_file = Path(self.tmp.name) / "prose.json"
        prose_file.write_text(json.dumps(partial))
        code, out = self.run_cli("report", "--full", "--session", "lead", "--prose", str(prose_file))
        self.assertEqual(code, 1)
        self.assertIn("goal", out)
        self.assertIn("accuracy", out)

    def test_report_saves_a_dated_record_with_metadata(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        for n, f in zip((900, 901), self.led["findings"]):
            findings.file_issue(self.led, "lead", f["id"], n)
        findings.save(self.path, self.led)
        prose = {k: f"{k.capitalize()}: text."
                 for k in (*findings.PROSE, *check_report.LENSES)}
        prose["read and unknown"] = "Unknown: nothing.\nCodified: none."
        prose_file = Path(self.tmp.name) / "prose.json"
        prose_file.write_text(json.dumps(prose))
        issues = [{"number": 900, "state": "OPEN", "stateReason": None},
                  {"number": 901, "state": "CLOSED", "stateReason": "COMPLETED"}]
        with mock.patch.object(findings, "run", fake_run([], issues)):
            code, out = self.run_cli("report", "--full", "--session", "lead",
                                     "--prose", str(prose_file))
        self.assertEqual(code, 0, out)
        record_dir = Path(self.path).parent / "runs"
        self.assertTrue(record_dir.exists())
        records = list(record_dir.glob("*-record.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertIn("date", record)
        self.assertIn("commit", record)
        self.assertIn("line_count", record)
        self.assertIn("counts", record)
        self.assertEqual(record["line_count"], 2)

    def test_report_passes_the_check_once_prose_is_complete_and_refuses_lens_rows_left_out(self):
        prose = self.filed_report_prose()
        prose_file = Path(self.tmp.name) / "prose.json"
        prose_file.write_text(json.dumps(prose))
        issues = [{"number": 900, "state": "OPEN", "stateReason": None},
                  {"number": 901, "state": "CLOSED", "stateReason": "COMPLETED"}]
        calls = []
        with mock.patch.object(findings, "run", fake_run(calls, issues)):
            code, out = self.run_cli("report", "--full", "--session", "lead",
                                     "--prose", str(prose_file))
        self.assertEqual(code, 0, out)
        listing = next(c for c in calls if c[:2] == ["gh", "issue"])
        self.assertGreaterEqual(int(listing[listing.index("--limit") + 1]), 600)
        script_counts = [sum(s in " ".join(c) for c in calls)
                         for s in ("sweep.py", "cut_measure.py")]
        self.assertEqual(script_counts, [1, 1])
        self.assertIn("| a \\| b c |", out)
        self.assertIn("| Over-engineering and unused parts | Checked, nothing found by", out)
        self.assertEqual(check_report.check(out), [])
        self.assertTrue(Path(self.path).exists(), "ledger should persist after report --full")
        run_fn = scripts_print_run(fake_run([], issues))
        with mock.patch.object(findings, "run", run_fn):
            code, out = self.run_cli("report", "--full", "--session", "lead",
                                     "--prose", str(prose_file))
        self.assertEqual(code, 0, out)
        self.assertIn("| Leftovers | Checked, nothing found in batch", out)
        check_problems = check_report.check(out)
        self.assertTrue(any("findings never mention the lens: test necessity" in p
                            for p in check_problems))
        msg = "ledger should persist after second report --full"
        self.assertTrue(Path(self.path).exists(), msg)
        with mock.patch.object(findings, "run", fake_run([])):
            code, out = self.run_cli("report", "--full", "--final", "--session", "lead",
                                     "--prose", str(prose_file))
        self.assertEqual(code, 0, out)
        msg = "ledger should be deleted after report --full --final"
        self.assertFalse(Path(self.path).exists(), msg)


class Flagged(unittest.TestCase):
    def test_flagged_skips_debt_header_and_debt_rows_for_sweep(self):
        sweep_out = ("unused-def  a.py:1  not used\norphan  b.py:2  orphaned\n"
                     "debt:\ndebt  c.py:3  shortcut: reason\n")
        rows = findings_report._flagged("sweep.py", sweep_out)
        self.assertEqual(len(rows), 2)
        self.assertNotIn("debt:", rows)
        for row in rows:
            self.assertNotIn("debt  ", row)

    def test_flagged_filters_flagged_test_rows_for_cut_measure(self):
        cut_out = "test\tt.py\t9\t1\t1\t0\t0\t3\ncommit\tabc\t1\ntest\tx.py\t5\t0\t0\t0\t0\t1\n"
        rows = findings_report._flagged("cut_measure.py", cut_out)
        self.assertEqual(len(rows), 1)
        self.assertIn("test\tt.py\t9\t1\t1\t0\t0\t3", rows)


if __name__ == "__main__":
    unittest.main()
