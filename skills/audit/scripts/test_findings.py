import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
import audit
import audit_ledger
import findings
from test_screens import _sealed_inside

sys.path.insert(0, str(findings.BACKLOG_SKILL / "scripts"))
import check_story_format  # noqa: E402
from lib import gh_budget  # noqa: E402


def fake_run(calls, issues=(), answer=lambda args, line: None):
    """Stands in for findings.run: records each command, answers gh issue list with `issues`, files as issue 100+n.
    `answer` takes the arguments and their joined line, and a (code, stdout, stderr) it returns wins."""
    def run(args, cwd=None, input=None, env=None):
        calls.append(args)
        line, out = " ".join(args), ""
        if given := answer(args, line):
            return subprocess.CompletedProcess(args, *given)
        if "cut_measure.py" in line:  # unflagged rows, so the lens stays clean
            out = "test\tt.py\t9\t1\t0\t0\t0\t3\ncommit\tabc\t1\n"
        elif "sweep.py" in line:  # debt only: over-engineering still gets its clean row
            out = "debt:\ndebt        a.py:1  shortcut: x\n"
        elif args[:2] == ["gh", "issue"]:
            out = json.dumps(list(issues))
        elif args[0] == "gh" and "POST" in args and "sub_issues" not in line:
            out = f"{100 + len(calls)} {1000 + len(calls)}\n"
        return subprocess.CompletedProcess(args, 0, out, "")
    return run


def bodies(args):
    return [Path(a[len("body=@"):]).read_text(encoding="utf-8") for a in args if a.startswith("body=@")]


def item(**kw):
    base = {"lens": "Accuracy", "priority": "P1", "where": "a.py:1", "defect": "wrong count",
            "evidence": "wc -l a.py", "fix": "correct it"}
    base.update(kw)
    return base


def architecture_text(omit=(), **parts):
    """A "## Architecture" section: the architect role's five parts, one line each, any overridden by `parts`
    and any in `omit` left out, to test a report missing one of them."""
    lines = [f"**{p}**: {parts.get(p, p.lower() + ' text')}" for p in findings.ARCHITECTURE_PARTS if p not in omit]
    return "## Architecture\n\n" + "\n\n".join(lines) + "\n"


def design_row(**kw):
    base = {"files": ["skills/old.md"], "label": "delete", "what": "the old guide.",
            "evidence": "sweep.py finds no caller.", "loses": "the reader loses nothing, it was never linked.",
            "replaces": "the new guide at skills/new.md."}
    base.update(kw)
    return base


def write_design(tmp, design):
    """Writes `design` as the design.json a --design flag names, and returns its path."""
    path = Path(tmp) / "design.json"
    path.write_text(json.dumps(design))
    return str(path)


def plan_group(ids, **kw):
    """A roles' filing plan group, the shape `plan_record` stores: finding ids by root cause, with its story title,
    existing candidates, options, a recommendation, a priority with its reason and a measure."""
    base = {"ids": list(ids), "title": "the shared counter drifts", "candidates": "skills/a.md, scripts/b.py",
            "options": "leave it, or fix the shared counter", "recommendation": "fix the shared counter",
            "priority": "P1", "priority_reason": "it returns in every audit",
            "measure": "this finding returning, from the audit's own findings log, over 30 days, target zero"}
    base.update(kw)
    return base


def write_cut(tmp, **found):
    """Writes the cut record a `step --step cut --from` flag names: every check found nothing, but for FOUND's rows."""
    path = Path(tmp) / "cut.json"
    path.write_text(json.dumps({**{c: [] for c in findings.CUT_CHECKS}, **found}))
    return str(path)


def write_plan(tmp, groups):
    """Writes `groups` as the plan.json a `plan --from` flag names, and returns its path."""
    path = Path(tmp) / "plan.json"
    path.write_text(json.dumps(groups))
    return str(path)


def collect_bodies(posted):
    """An `answer` for fake_run that skips the format and repo-name gates and records every posted body."""
    def answer(args, line):
        if "check_story_format.py" in line or "repo_name_guard.py" in line:
            return None
        posted.extend(bodies(args))
    return answer


def story_problems(text, root):
    """What `check_story_format.py --new` finds in `text`, less a named check that cannot run inside a builder's sandbox-exec."""
    sealed = _sealed_inside()
    return [p for p in check_story_format.check_body(text, root=str(root), files=True, fit=True, new=True)
            if not (sealed and p[0].startswith("Named check"))]


def confirm(led, fid, priority="P1"):
    findings.verdict(led, "lead", fid, "fresh-reader", "confirmed", priority)


class Base(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(audit_ledger, "blobs", lambda repo: {}))  # these targets are no git repos
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "audits" / "owner__repo" / "AUDIT-FINDINGS.json")
        self.led = findings.start(self.path, "repo", "lead", ["skills", "scripts"])
        self.led["steps"] = list(audit.route_steps("whole"))  # every step ran, so a test of filing starts past the gate
        findings.save(self.path, self.led)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, run=None):
        out = io.StringIO()
        run = run or fake_run([])
        gh = lambda args, **_: run(["gh", *args])  # noqa: E731  _gh calls gh_budget.run, which the fake answers like findings.run
        with redirect_stdout(out), mock.patch.object(findings, "run", run), mock.patch.object(gh_budget, "run", gh):
            code = findings.main(["findings.py", self.path, *args])
        return code, out.getvalue()

    def assertRefused(self, fn, *args):
        with self.assertRaises(findings.Refused):
            fn(*args)

    def cross_all(self):
        for c in self.led["chunks"]:
            findings.done(self.led, c)
        findings._merge(self.led, "lead")
        return self.led["merged"]


class OneLedger(Base):
    def test_a_worktree_with_no_backlog_config_reads_the_main_checkouts(self):
        from _support import linked_worktree
        main, work = linked_worktree(tempfile.mkdtemp())
        (main / "docs").mkdir()
        (main / "docs" / "backlog-config.json").write_text('{"repoOwner": "o", "repoName": "r"}')  # not tracked, so the worktree has none
        self.assertEqual("o/r", findings._slug(work)[1])

    def test_two_sessions_that_add_at_once_keep_both_findings_under_different_numbers(self):
        real_add, codes = findings.add, []

        def slow_add(led, chunk, it):
            time.sleep(0.05)  # widens the window between one session's load and its save
            return real_add(led, chunk, it)

        def add_one(n):
            codes.append(findings.main(["findings.py", self.path, "add", "--chunk", "skills", "--lens", "Accuracy",
                                        "--priority", "P1", "--where", f"a{n}.py:1", "--defect", f"defect {n}",
                                        "--evidence", "wc -l a.py", "--fix", "correct it"]))
        threads = [threading.Thread(target=add_one, args=(n,)) for n in (1, 2)]
        with mock.patch.object(findings, "add", slow_add), mock.patch.object(findings, "print", create=True):
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual([0, 0], codes)
        self.assertEqual(["F1", "F2"], sorted(f["id"] for f in findings.load(self.path)["findings"]))

    def test_every_chunk_writes_one_ledger_with_one_numbering(self):
        self.assertEqual(self.run_cli("add", "--chunk", "skills", "--lens", "Voice", "--priority", "P2",
                                      "--where", "s.md:3", "--defect", "fragment", "--evidence", "line 3",
                                      "--fix", "rewrite")[1].strip(), "F1")
        src = Path(self.tmp.name) / "chunk.json"
        src.write_text(json.dumps([item(), item(where="b.py:2", defect="other")]))
        self.assertEqual(self.run_cli("add", "--chunk", "scripts", "--from", str(src))[1].split(), ["F2", "F3"])
        fid = findings.add(self.led, "scripts", item(
            kind="strategic", defect="misses the retention goal",
            evidence="olivercode report shows 42% weekly retention; docs/PRODUCT.md names a goal of 60%, a gap of 18 points"))
        self.assertEqual(findings._find(self.led, fid)["kind"], "strategic")
        led = findings.load(self.path)
        self.assertEqual([f["id"] for f in led["findings"]], ["F1", "F2", "F3"])

    def test_a_ledger_under_the_home_that_cannot_be_read_is_set_aside_and_a_newer_one_is_not_replaced(self):
        home = Path(self.tmp.name) / "home"
        with mock.patch.dict("os.environ", {"OLIVERCODE_HOME": str(home)}):
            path = home / "audits" / "owner__repo" / "AUDIT-FINDINGS.json"
            findings.start(path, "repo", "lead", ["a"])
            self.assertRefused(findings.start, Path(self.tmp.name) / "none.json", "", "lead", ["a"])  # no target named
            path.write_text("{torn")
            self.assertRefused(findings.load, path)
            self.assertEqual("{torn", next((home / "backups").glob("AUDIT-FINDINGS.json.bad-*")).read_text())
            findings.start(path, "repo", "lead", ["a"])
            path.write_text('{"v": 99, "chunks": {}}')
            self.assertRefused(findings.save, path, {"target": "x"})
            self.assertIn('"v": 99', path.read_text())

    def test_a_whole_target_past_the_file_limit_is_refused_one_chunk_and_starts_in_three(self):
        with tempfile.TemporaryDirectory() as target:  # not a git repo, so the pending files are stood in for
            names = [f"f{i}.txt" for i in range(findings.CHUNK_FILE_LIMIT + 1)]
            pending = self.enterContext(mock.patch.object(audit_ledger, "pending", return_value=names))
            one = Path(self.tmp.name) / "one" / "AUDIT-FINDINGS.json"
            with self.assertRaises(findings.Refused) as ctx:
                findings.start(one, target, "lead", ["all"])
            self.assertIn(f"{findings.CHUNK_FILE_LIMIT + 1} files left to read", str(ctx.exception))
            self.assertIn("limit for one chunk", str(ctx.exception))
            self.assertFalse(one.exists())
            three = Path(self.tmp.name) / "three" / "AUDIT-FINDINGS.json"
            findings.start(three, target, "lead", ["a", "b", "c"])
            self.assertEqual(sorted(findings.load(three)["chunks"]), ["a", "b", "c"])
            pending.return_value = names[:20]  # a large repo with 20 files changed since the last audit reads them in one chunk
            findings.start(Path(self.tmp.name) / "few" / "AUDIT-FINDINGS.json", target, "lead", ["all"])

    def test_a_second_start_and_a_finding_off_the_schema_are_refused(self):
        findings.save(self.path, {**self.led, "steps": []})  # an open audit, since the report step is not done
        self.assertRefused(findings.start, self.path, "repo", "other", ["x"])
        findings.save(self.path, self.led)
        for chunk, bad in (("skills", item(priority="high")), ("skills", item(lens="style")), ("skills", item(fix="")),
                           ("nowhere", item()), ("skills", item(kind="strategic", evidence="users say it feels slow")),
                           ("skills", item(kind="opinion"))):
            with self.subTest(bad=bad, chunk=chunk):
                self.assertRefused(findings.add, self.led, chunk, bad)


class OneCoordinator(Base):
    def test_only_the_coordinator_files_and_reports(self):
        findings.add(self.led, "skills", item())
        self.assertRefused(findings.file_issue, self.led, "chunk-session", "F1", 900)
        confirm(self.led, "F1")
        findings.file_issue(self.led, "lead", "F1", "#900")
        self.assertRefused(findings.report_full, self.led, "chunk-session", self.led["target"])

    def test_a_finding_added_after_verdicts_started_is_accepted_and_filing_merges_it(self):
        findings.add(self.led, "skills", item())
        confirm(self.led, "F1")
        findings.add(self.led, "scripts", item(where="b.py:2", defect="wrong count"))  # same defect, a later chunk
        findings.add(self.led, "scripts", item(where="c.py:3", defect="other"))
        findings.file_issue(self.led, "lead", "F1", 900)
        self.assertEqual(self.led["merged"], {"F2": "F1"})
        self.assertEqual([f["id"] for f in self.led["findings"]], ["F1", "F3"])
        findings.add(self.led, "scripts", item(where="d.py:4", defect="wrong count"))  # after filing: kept apart
        self.assertEqual([f["id"] for f in self.led["findings"]], ["F1", "F3", "F4"])


class CrossPass(Base):
    def test_a_later_finding_keeps_its_row_beside_a_filed_or_dropped_one_and_a_command_is_no_location(self):
        findings.add(self.led, "skills", item(rule="one home", defect="first"))
        findings.add(self.led, "skills", item(where="b.py:2", defect="second"))
        self.cross_all()
        confirm(self.led, "F1")
        findings.file_issue(self.led, "lead", "F1", 900)
        findings.verdict(self.led, "lead", "F2", "fresh-reader", "rejected")
        self.led["chunks"]["scripts"]["done"] = False
        findings.add(self.led, "scripts", item(rule="one home", defect="third"))
        findings.add(self.led, "scripts", item(where="b.py:2", defect="fourth"))
        findings.add(self.led, "scripts", item(where="`olivercode status` prints it", defect="fifth"))
        findings.add(self.led, "scripts", item(where="`olivercode status` prints it", defect="sixth"))
        findings.done(self.led, "scripts")
        self.assertEqual(self.cross_all(), {})
        self.assertEqual(len(self.led["findings"]), 6)

    def test_duplicates_across_chunks_merge_and_keep_the_higher_priority(self):
        findings.add(self.led, "skills", item(priority="P2", defect="Wrong count."))
        findings.add(self.led, "scripts", item(priority="P0", where="z.py:9", defect="wrong count"))
        findings.add(self.led, "scripts", item(where="b.py:2", defect="other"))
        self.assertEqual(self.cross_all(), {"F2": "F1"})
        f1 = self.led["findings"][0]
        self.assertEqual((f1["priority"], f1["chunks"], f1["where"]), ("P0", ["scripts", "skills"], ["a.py:1", "z.py:9"]))
        confirm(self.led, "F1")
        self.assertEqual(findings.file_issue(self.led, "lead", "F2", 901), "F1")
        self.assertRefused(findings.add, self.led, "skills", item(defect="late"))

    def test_a_test_cut_with_the_defect_of_another_lens_is_not_merged_into_it_and_keeps_its_failing_run(self):
        findings.add(self.led, "skills", item(defect="same"))
        findings.add(self.led, "scripts", item(lens="test necessity", where="z.py:9", defect="same", red="t.py::test_a"))
        self.cross_all()
        self.assertEqual(2, len(self.led["findings"]))
        findings.verdict(self.led, "lead", "F1", "fresh-reader", "confirmed", "P1")
        findings.verdict(self.led, "lead", "F2", "fresh-reader", "confirmed", "P1")
        self.assertEqual(["confirmed", "unproven"], [f["verdict"]["status"] for f in self.led["findings"]])  # no failing run of the kept test yet
        findings.verdict(self.led, "lead", "F2", "fresh-reader", "confirmed", "P1", evidence="t.py::test_a failed")
        del self.led["findings"][1]["red"]  # a ledger from before the red field has none
        findings.verdict(self.led, "lead", "F2", "fresh-reader", "confirmed", "P1")
        self.assertEqual("confirmed", self.led["findings"][1]["verdict"]["status"])

    def test_a_rule_broken_in_two_chunks_becomes_one_finding(self):
        findings.add(self.led, "skills", item(rule="no contrast framing", defect="contrast in s.md"))
        findings.add(self.led, "scripts", item(rule="No contrast framing", where="c.py:4", defect="contrast in c.py"))
        findings.add(self.led, "skills", item(rule="one home", where="d.md:1", defect="two homes"))
        self.assertEqual(self.cross_all(), {"F2": "F1"})
        self.assertEqual(len(self.led["findings"]), 2)

    def test_two_findings_on_one_line_keep_both_defects_fixes_and_the_higher_priority(self):
        findings.add(self.led, "skills", item(priority="P1", where="a.py:5", defect="drops text", evidence="e1", fix="fix one"))
        findings.add(self.led, "scripts", item(priority="P0", where="a.py:5", defect="wrong id", evidence="e2", fix="fix two"))
        self.cross_all()
        (row,) = self.led["findings"]
        self.assertEqual("P0", row["priority"])
        for text in ("drops text", "wrong id", "e1", "e2", "fix one", "fix two"):
            self.assertIn(text, " ".join((row["defect"], row["evidence"], row["fix"])))


class OneReport(Base):
    def test_a_confirmed_p2_is_held_until_a_story_or_a_reason_is_given(self):
        findings.add(self.led, "skills", item(priority="P2", lens="Voice", defect="fragment"))
        self.cross_all()
        confirm(self.led, "F1", "P2")
        self.assertEqual([[f["id"] for f in fs] for fs in findings.group(self.led["findings"])], [["F1"]])
        findings.file_issue(self.led, "lead", "F1", "", "a rewrite answers it")
        self.assertEqual(findings.group(self.led["findings"]), [])

class Verdicts(Base):
    def crossed(self, n=1):
        for i in range(n):
            findings.add(self.led, "skills", item(where=f"a.py:{i}", defect=f"d{i}"))
        self.cross_all()

    def test_an_unjudged_or_unconfirmed_finding_is_not_filed(self):
        self.crossed()
        self.assertRefused(findings.file_issue, self.led, "lead", "F1", 900)

    def test_report_refuses_a_confirmed_finding_with_no_story_and_no_reason_until_one_is_given(self):
        self.crossed(2)
        confirm(self.led, "F1", "P1")
        confirm(self.led, "F2", "P1")
        self.assertRefused(findings._ready, self.led, "lead")
        findings.file_issue(self.led, "lead", "F1", 0, "a rewrite answers it")
        findings.file_issue(self.led, "lead", "F2", 900)
        findings._ready(self.led, "lead")
        self.led["steps"] = ["map", "outcome", "read", "verify", "cut", "screens", "system"]
        findings.plan_record(self.led, "lead", [plan_group(["F1"])])  # F2 holds no plan group, and an open story holds it
        findings._ready(self.led, "lead")

    def test_the_writer_of_a_finding_cannot_judge_it(self):
        findings.add(self.led, "skills", item(author="ann"))
        self.crossed()
        for reader in ("skills", "ann"):  # the chunk that wrote it, and the author named on it
            with self.subTest(reader=reader), self.assertRaises(findings.Refused):
                findings.verdict(self.led, "lead", "F1", reader, "confirmed", "P1")

    def test_unproven_names_its_blocker_carries_no_priority_and_its_row_shows_both(self):
        self.crossed()
        self.assertRefused(findings.verdict, self.led, "lead", "F1", "reader", "unproven")
        findings.verdict(self.led, "lead", "F1", "reader", "unproven", blocker="needs the prod log")
        self.assertIsNone(self.led["findings"][0]["priority"])
        self.assertRefused(findings.file_issue, self.led, "lead", "F1", 900)
        row = findings._finding_row(self.led["findings"][0])
        self.assertIn("Unproven, no priority", row)
        self.assertIn("needs the prod log", row)

    def test_a_later_unproven_verdict_leaves_a_confirmed_one(self):
        self.crossed()
        confirm(self.led, "F1", "P1")
        findings.verdict(self.led, "lead", "F1", "reader", "unproven", blocker="no run")
        self.led["chunks"]["skills"]["done"] = False  # a later wave's line, merged into the same finding
        findings.add(self.led, "skills", item(where="a.py:0", defect="d0", priority="P0"))
        findings.done(self.led, "skills")
        findings._merge(self.led, "lead")
        findings.verdict(self.led, "lead", "F1", "reader", "unproven", blocker="no run")
        (row,) = self.led["findings"]
        self.assertEqual(("confirmed", "P1"), (row["verdict"]["status"], row["priority"]))

    def test_a_confirmed_finding_needs_a_priority_and_a_known_status(self):
        self.crossed()
        for status, prio in (("confirmed", ""), ("maybe", "P1")):
            self.assertRefused(findings.verdict, self.led, "lead", "F1", "reader", status, prio)
        kept = "tests/test_a.py::T::test_keep"
        cut = dict(item(lens="Test necessity", where="tests/test_a.py:9", defect="duplicate test"), red=kept)
        self.led["chunks"]["skills"]["done"] = False
        self.assertRefused(findings.add, self.led, "skills", {**cut, "red": ""})
        self.assertRefused(findings.add, self.led, "skills", {**cut, "red": "test_keep"})
        findings.add(self.led, "skills", cut)
        self.assertEqual(["web/a.test.mjs::suite::case"], findings.KEPT_TEST.findall("kept web/a.test.mjs::suite::case"))
        self.assertEqual(("web/a.test.js::x", "web/b.test.js::y"), findings.CUT.search("cut web/a.test.js::x, kept web/b.test.js::y").groups())
        confirmed = (self.led, "lead", "F2", "reader", "confirmed", "P2")
        findings.verdict(*confirmed)  # no failing run: unproven, its blocker names the run
        self.assertEqual("unproven", findings._find(self.led, "F2")["verdict"]["status"])
        findings.verdict(*confirmed, evidence=f"{kept} passed")
        self.assertEqual("unproven", findings._find(self.led, "F2")["verdict"]["status"])
        findings.verdict(*confirmed, evidence=f"removed the guarded lines; {kept} failed")
        self.assertEqual("confirmed", findings._find(self.led, "F2")["verdict"]["status"])

    def test_a_note_in_the_red_field_of_a_finding_that_is_no_test_cut_does_not_hold_its_verdict(self):
        findings.add(self.led, "skills", item(defect="wrong count", red="a note, not a test"))
        findings.add(self.led, "skills", item(defect="other count", where="b.py:1"))
        self.led["findings"][1]["red"] = "t.py::test_a"  # a record written before this kept red on every lens
        self.cross_all()
        findings.verdict(self.led, "lead", "F1", "fresh-reader", "confirmed", "P1")
        findings.verdict(self.led, "lead", "F2", "fresh-reader", "confirmed", "P2")
        self.assertEqual([("confirmed", "P1"), ("confirmed", "P2")],
                         [(f["verdict"]["status"], f["priority"]) for f in self.led["findings"]])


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
        self.led["chunks"]["B1"] = {"done": False}  # still reading: its verdict lines leave it open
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
        reject = self.enterContext(mock.patch.object(audit_ledger, "reject", return_value=True))
        code, out = self.run_cli("verdicts", "--from", str(src), "--claims", str(claims), "--session", "lead",
                                 run=fake_run(calls))
        led = findings.load(self.path)
        self.assertEqual(code, 0, out)
        self.assertEqual([(f["lens"], f["priority"], f["verdict"]["status"], f["claim"]) for f in led["findings"]],
                         [("accuracy", "P1", "confirmed", "B1-R1"), ("self-containment", "P2", "confirmed", "B1-R3"),
                          ("accuracy", None, "unproven", "B1-R4")])
        self.assertEqual(reject.call_count, 1)
        self.assertEqual(reject.call_args.args[1], "b.py")  # the rejected claim's file, remembered in-process
        self.assertIn("(1 remembered)", out)
        self.assertFalse(led["chunks"]["B1"]["done"])  # a verdict line does not close the chunk
        findings.add(led, "B1", item(where="e.py:1", defect="found after the verdicts"))
        (claims / "Z9-R1.txt").write_text("- **Z9-R1** Accuracy, suspected. `e.py:5` counts wrong.\n")
        src.write_text("Z9-R1 | confirmed | P1 | ran the count | fix it\n")
        refused, out = self.run_cli("verdicts", "--from", str(src), "--claims", str(claims), "--session", "lead")
        self.assertEqual(1, refused)  # a chunk the audit never named is refused
        self.assertIn("Z9", out)
        (claims / "B2-R1.txt").write_text(
            "- **B2-R1** Accuracy, suspected. `d.py:4` counts wrong.\n")
        src.write_text("B2-R1 | confirmed | P2 | ran the count | fix it\n")
        code, out = self.run_cli("verdicts", "--from", str(src), "--claims", str(claims), "--session", "lead")
        # A later same-lens claim citing d.py:4 merges into the earlier unproven B1-R4 without
        # findings.py's _absorb raising on min(None, "P2") (F185).
        self.assertEqual(code, 0, out)
        led = findings.load(self.path)
        findings._merge(led, "lead")
        merged = led["findings"]
        self.assertEqual(len(merged), 3)
        self.assertEqual(next(f for f in merged if f["claim"] == "B1-R4")["priority"], "P2")

    def test_group_holds_one_job_in_one_story_and_a_dropped_finding_in_none(self):
        found = [fnd("F1", "skills/a.md:1", "P0"), dict(fnd("F2", "skills/a.md:2", "P1"), job="count"),
                 dict(fnd("F3", "skills/a.md:3"), job="count")]
        self.assertEqual([[f["id"] for f in fs] for fs in findings.group(found)], [["F1"], ["F2", "F3"]])
        self.assertEqual(findings.group([dict(f, reason="a rewrite answers it") for f in found]), [])
        plan = {"groups": [plan_group(["F1"])]}
        self.assertEqual([[f["id"] for f in fs] for fs in findings.group(found, plan)],
                         [["F1"], ["F2", "F3"]])  # the plan group, then the job fallback for the finding it leaves out
        text = findings.body(1, found[1:], ["skills/a.md"])
        for part in ("findings F2, F3", "Finding F2 is fixed", "Finding F3 is fixed", "ran F2", "ran F3",
                     "Priority: P1.", "Size goal: the same size or smaller"):
            self.assertIn(part, text)
        self.assertIn("`test -s skills/a.md`", text)  # a document change names a check that holds
        self.assertIn("`test ! -e skills/old.md`", findings.body(1, found[:1], ["skills/old.md"], row=design_row()))  # a deleted file is checked gone
        text = findings.body(1, [dict(found[0], defect="see <name> at Line 17")], ["skills/a.md"])
        self.assertIn("see name at line", text)
        self.assertIn("the open-story check", text)
        self.assertNotIn("closed stories", text)
        self.assertNotIn("Removes tests:", text)
        cut = dict(fnd("F1", "tests/test_a.py::test_dup", "P1"), lens="test necessity",
                   fix="cut tests/test_a.py::test_dup, kept tests/test_a.py::test_keep; "
                       "cut tests/test_a.py::test_two, kept tests/test_a.py::test_other")
        removes = "Removes tests: tests/test_a.py::test_dup, tests/test_a.py::test_two\n"
        self.assertIn(removes + "Files area: tests/test_a.py\n", findings.body(1, [cut], ["tests/test_a.py"]))
        grp = plan_group([f["id"] for f in found[1:]])
        plan_text = lambda: findings.body(1, found[1:], ["skills/a.md"], target=str(self.target), plan=grp)
        valid = lambda t: self.assertEqual(story_problems(t, self.target), [])
        for part in ("Discovery: the plan step's read-roles agent",
                     "Options considered: leave it, or fix the shared counter",
                     "Existing candidates: skills/a.md, scripts/b.py",
                     "Measure: this finding returning, from the audit's own findings log, over 30 days, target zero"):
            self.assertIn(part, plan_text())
        valid(plan_text())
        grp["question"] = "should the shared counter move to one file?"
        grp["answer"] = "yes, move it to scripts/lib/counter.py"
        self.assertIn("Open question: should the shared counter move to one file? Searched the ledger and "
                      "docs/PRODUCT.md; recommend yes, move it to scripts/lib/counter.py.", plan_text())
        valid(plan_text())
        self.assertIn("priority P1 because it returns in every audit", plan_text())
        grp["priority"] = "P0"  # the group is not the priority of its highest finding, so the reason is not its
        self.assertIn("priority P1.", plan_text())
        self.assertNotIn("because it returns in every audit", plan_text())
        valid(plan_text())

    def test_a_finding_the_story_does_not_carry_is_refused_by_name(self):
        f = fnd("F7", "skills/a.md:1")
        with mock.patch.object(findings, "body", return_value="a story with no finding in it"):
            with self.assertRaisesRegex(findings.Refused, "F7 is held by no story"):
                findings._check(self.led, "cfg", "acme/widgets", Path(self.tmp.name) / "s.md", [f],
                                ["skills/a.md"], "title", 1)

    def test_a_bare_file_name_the_root_lacks_is_left_out_and_a_folder_path_is_created(self):
        f = dict(fnd("F8", "skills/a.md:1"), fix="add the rule to SKILL.md; add skills/new/rule.md")
        self.led["target"] = self.tmp.name
        with mock.patch.object(findings, "body", return_value="F8 is in this story") as body, \
                mock.patch.object(findings, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            findings._check(self.led, "cfg", "acme/widgets", Path(self.tmp.name) / "s.md", [f], [], "title", 1)
        args, kwargs = body.call_args
        self.assertEqual(args[2], ["skills/new/rule.md"])
        self.assertEqual(kwargs["new"], ["skills/new/rule.md"])

    def test_the_change_line_names_the_findings_function_and_the_do_list_holds_its_steps(self):
        f = dict(fnd("F9", "skills/audit/scripts/audit.py:60::due", "P1"),
                 fix="split due into two helpers; keep require unchanged")
        text = findings.body(1, [f], ["skills/audit/scripts/audit.py"])
        self.assertIn("Change: edit skills/audit/scripts/audit.py::due, "
                      "split due into two helpers; keep require unchanged\n", text)
        self.assertIn("**Do**\n- Split due into two helpers\n- Keep require unchanged", text)
        self.assertIn("Tests: change the tests that cover these files, run the repo's validation command", text)
        self.assertNotIn("ran F9`", text.split("Tests:")[1])
        # A method call is no file, App.tsx is whole, a step keeps its case, and a figure counts only as saved lines.
        g = dict(f, fix="call audit.close(session) in App.tsx; keep SKILL.md and repoOwner", evidence="the file is 1004 lines")
        self.assertEqual(sorted({n for n in findings.FILE_NAME.findall(g["fix"])}), ["App.tsx", "SKILL.md"])
        self.assertIn("- Keep SKILL.md and repoOwner", findings._do_list(g["fix"]))
        self.assertEqual(findings._size([g]), "XS")
        self.assertEqual(findings._size([dict(g, fix="removes 120 lines")]), "M")
        # No function named on the where line: the Change line names the file alone.
        self.assertIn("Change: edit skills/a.md, fix F1\n", findings.body(1, [fnd("F1", "skills/a.md:1")], ["skills/a.md"]))

    def test_stories_dry_run_files_nothing_and_a_real_run_files_only_what_has_no_issue(self):
        long = "the count is wrong " * 8 + "so it reads the file once"
        findings.add(self.led, "skills", item(where="scripts/b.py:2", defect=long))
        self.judged("skills/a.md:1")
        calls = []
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", "--dry-run", run=fake_run(calls))
        self.assertEqual(code, 0, out)
        self.assertIn("stories: 2 planned", out)
        self.assertFalse([c for c in calls if "POST" in c])
        title = next(l for l in out.splitlines() if l.startswith("F1 | ")).split(" | ")[2]
        self.assertLessEqual(len(title), 80)
        self.assertTrue(long.startswith(title) and long[len(title)] == " ", title)  # a whole word, not a cut mid-word
        calls = []
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run(calls))
        self.assertEqual(code, 0, out)
        self.assertEqual(len([c for c in calls if c[0] == "gh" and c[4:5] == ["repos/acme/widgets/issues"]]), 2)
        self.assertTrue(any("batch_project.py" in " ".join(c) for c in calls))
        self.assertTrue(all(f["issue"] for f in findings.load(self.path)["findings"]))
        calls = []
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run(calls))
        self.assertEqual(code, 0, out)
        self.assertFalse([c for c in calls if "POST" in c])

    def test_a_batch_failure_after_an_error_keeps_the_first_error(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        links = []

        def answer(args, line):
            if "batch_project.py" in line:
                return 1, "", "board refused"
            if "sub_issues" in line:
                links.append(args)
                return int(len(links) == 2), "", "link refused"
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run([], answer=answer))
        self.assertEqual(code, 1)
        self.assertIn("not linked to #1", out)
        self.assertNotIn("board refused", out)

    def held(self, *defects, lens="Accuracy", gate=None):
        """Findings confirmed with their gate, and the calls a `stories` run makes."""
        for i, d in enumerate(defects):
            findings.add(self.led, "skills", item(where=f"skills/f{i}.md:1", defect=d, lens=lens))
        self.cross_all()
        for f in self.led["findings"]:
            confirm(self.led, f["id"])
            if gate is not None:
                f["verdict"]["gate"] = gate
        findings.save(self.path, self.led)

    def stories_run(self, answer=lambda args, line: None):
        calls, posted = [], []
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead",
                                 run=fake_run(calls, answer=lambda a, line: answer(a, line) or collect_bodies(posted)(a, line)))
        return code, out, calls, posted

    def test_a_finding_that_needs_the_owner_is_filed_held_in_backlog_and_the_owner_gets_one_count(self):
        self.held("unused module", lens="leftovers")
        code, out, calls, _ = self.stories_run()
        self.assertEqual(code, 0, out)
        self.assertEqual(1, len([c for c in calls if "labels[]=held-in-backlog" in c]))
        self.assertEqual(1, out.count("needs the owner: 1"))

    def test_a_security_finding_in_a_public_repo_makes_no_issue_and_posts_only_the_count(self):
        self.held("leaks a password", "wrong count")
        code, out, calls, posted = self.stories_run()
        secret, other = findings.load(self.path)["findings"]
        self.assertEqual((secret["reason"], bool(other["issue"])), (findings.SECURITY_HELD, True))
        self.assertEqual(1, len([c for c in calls if "title=wrong count" in " ".join(c)]))
        self.assertFalse([b for b in posted if "password" in b])
        self.assertNotIn("password", findings._finding_row(secret))
        self.assertIn("needs the owner: 1", out)

    def test_one_job_with_an_ordinary_and_a_gated_finding_files_two_stories_and_only_the_gated_is_held(self):
        self.held("wrong count", "unused module")
        self.led["findings"][1]["verdict"]["gate"] = "owner"
        for f in self.led["findings"]:
            f["job"] = "one-job"
        findings.save(self.path, self.led)
        self.assertEqual([[f["id"] for f in g] for g in findings.group(self.led["findings"])], [["F1"], ["F2"]])
        plain, gated = self.led["findings"]
        with self.assertRaisesRegex(findings.Refused, "mixes gates"):
            findings.plan_record(self.led, "lead", [plan_group([plain["id"], gated["id"]])])
        code, out, calls, _ = self.stories_run()
        self.assertEqual(1, len([c for c in calls if "labels[]=held-in-backlog" in c]))

    def test_an_ordinary_and_a_security_finding_on_one_line_stay_two_findings(self):
        findings.add(self.led, "skills", item(where="a.py:1", defect="leaks a password"))
        findings.add(self.led, "skills", item(where="a.py:1", defect="wrong count"))
        self.assertEqual(2, len(self.led["findings"]))  # the same place and lens, so merged before a verdict
        self.led["findings"][0]["verdict"] = {"status": "confirmed", "gate": "security"}
        self.led["findings"][1]["verdict"] = {"status": "confirmed", "gate": "none"}
        findings._merge(self.led, "lead")
        self.assertEqual(([f["id"] for f in self.led["findings"]], self.led["merged"]), (["F1", "F2"], {}))

    def test_a_confirmed_finding_with_no_gate_is_held_for_the_owner(self):
        self.held("wrong count")
        del self.led["findings"][0]["verdict"]["gate"]
        findings.save(self.path, self.led)
        code, out, calls, _ = self.stories_run()
        self.assertEqual(1, len([c for c in calls if "labels[]=held-in-backlog" in c]))

    def file_now(self, reply, stories=(), story=None, answer=lambda args, line: None):
        """Runs audit.file_findings on the ledger with the grouping reader's `reply`, and returns (calls, ledger)."""
        calls, self.format_envs, base = [], [], fake_run([], answer=answer)

        def run(args, cwd=None, input=None, env=None):
            calls.append(args)
            if "check_story_format.py" in " ".join(args):
                self.format_envs.append((env or {}).get("OLIVERCODE_HEADLESS"))
            return base(args, cwd, input, env)
        self.led["steps"] = [s for s in audit.route_steps("whole") if s not in ("plan", "file", "report")]
        findings.save(self.path, self.led)
        gh = lambda args, **_: findings.run(["gh", *args])  # noqa: E731
        with mock.patch.object(findings, "run", run), mock.patch.object(gh_budget, "run", gh), \
                mock.patch("lib.model.run_cli", return_value={"structured": reply}), mock.patch("lib.open_issues.fetch", return_value=list(stories)), \
                mock.patch.dict("os.environ", {"OLIVERCODE_HOME": self.tmp.name}):
            audit.file_findings(str(self.target), self.path, "lead", story)
        return calls, findings.load(self.path)

    def test_an_open_story_that_holds_a_finding_gets_no_issue_and_its_number_is_recorded(self):
        self.judged("skills/a.md:1")
        self.led["epic"] = "5"
        calls, led = self.file_now({"groups": [], "covered": [{"id": "F1", "story": 77}]}, [{"number": 77, "title": "t", "body": ""}])
        self.assertEqual((led["findings"][0]["issue"], "file" in led["steps"]), (77, True))
        self.assertFalse([c for c in calls if "title=" in " ".join(c)])

    def test_an_audit_with_no_epic_makes_one_and_saves_its_number_before_any_story(self):
        self.judged("skills/a.md:1")
        saved = []
        real = findings.save
        with mock.patch.object(findings, "save", lambda p, led: (saved.append(led.get("epic")), real(p, led))[1]):
            calls, led = self.file_now({"groups": [], "covered": []}, answer=lambda a, line: (0, "42\n", "") if "title=Audit of" in line else None)
        self.assertEqual(led["epic"], "42")
        self.assertIn("42", saved)
        story = next(i for i, c in enumerate(calls) if "title=defect skills/a.md" in " ".join(c))
        self.assertLess(next(i for i, c in enumerate(calls) if "title=Audit of" in " ".join(c)), story)
        self.assertTrue(any("issues/42/sub_issues" in " ".join(c) for c in calls))

    def test_an_audit_story_in_a_drain_files_under_its_own_epic_and_the_plan_reader_is_the_role_read(self):
        self.judged("skills/a.md:1")
        body = json.dumps({"body": "Epic: #7\nPriority: P1."})
        reply = {"groups": [plan_group(["F1"])], "covered": []}

        def answer(args, line):
            if "check_story_format.py" in line:
                return None
            if line.endswith("repos/acme/widgets/issues/9"):
                return 0, body, ""
        calls, led = self.file_now(reply, story=9, answer=answer)
        self.assertEqual(led["epic"], "7")
        self.assertEqual(set(self.format_envs), {"1"})  # the plan's reader is the role read, so its story passes the role check
        self.assertTrue(any("issues/7/sub_issues" in " ".join(c) for c in calls))
        self.assertFalse(any("title=Audit of" in " ".join(c) for c in calls))

    def file_all(self, answer):
        """Runs `stories` with a fake gh `answer` and returns the exit code."""
        return self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run([], answer=answer))[0]

    def test_a_link_that_failed_is_made_on_the_next_run_and_no_second_issue_is_filed(self):
        self.judged("skills/a.md:1")
        posted, links = [], []

        def answer(args, line):
            posted.extend(bodies(args))
            if "sub_issues" in line:
                links.append(args)
                return 1, "", "link refused"
        self.assertEqual(self.file_all(answer), 1)
        led = findings.load(self.path)
        self.assertIn(f"<!-- audit:{led['audit']} F1 -->", posted[0])
        number = led["findings"][0]["issue"]
        self.assertEqual(list(led["unlinked"]), [str(number)])
        creates = []
        self.assertEqual(self.file_all(lambda args, line: creates.append(args) if "title=" in line else None), 0)
        self.assertEqual(creates, [])
        self.assertEqual(findings.load(self.path)["unlinked"], {})

    def test_a_refused_story_is_kept_with_its_text_and_the_others_are_filed_then_tried_again(self):
        self.judged("skills/a.md:1", "scripts/b.py:2", "docs/c.md:3")
        refuse = [True]

        def answer(args, line):
            if "check_story_format.py" in line and refuse and "defect scripts/b.py" in Path(args[2]).read_text(encoding="utf-8"):
                return 1, "MISSING a line. Fix: add it", ""
        self.assertEqual(self.file_all(answer), 1)
        by_id = {f["id"]: f for f in findings.load(self.path)["findings"]}
        self.assertEqual([bool(by_id[i]["issue"]) for i in ("F1", "F2", "F3")], [True, False, True])
        self.assertIn("MISSING a line", by_id["F2"]["refused"])
        self.assertNotIn("reason", by_id["F2"])
        refuse.clear()
        self.assertEqual(self.file_all(answer), 0)
        self.assertTrue(findings.load(self.path)["findings"][1]["issue"])

    def test_an_issue_made_by_a_run_that_stopped_is_found_by_its_mark_and_not_filed_again(self):
        self.judged("skills/a.md:1")
        audit_id = findings.load(self.path)["audit"]
        calls = []

        def answer(args, line):
            calls.append(args)
            if "--paginate" in args:
                self.assertIn(f"<!-- audit:{audit_id} ", args[-1])
                return 0, "150 1500 F1\n", ""
        self.assertEqual(self.file_all(answer), 0)
        self.assertFalse([c for c in calls if any(a.startswith("title=") for a in c)])
        self.assertTrue(any("sub_issue_id=1500" in c for c in calls))
        self.assertEqual(findings.load(self.path)["findings"][0]["issue"], 150)

    def test_board_fields_that_failed_to_save_are_set_on_the_next_run(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        self.assertEqual(self.file_all(lambda args, line: (1, "", "board refused") if "batch_project.py" in line else None), 1)
        self.assertEqual(sorted(findings.load(self.path)["owed"]), sorted(str(f["issue"]) for f in findings.load(self.path)["findings"]))
        sent = []

        def answer(args, line):
            if "batch_project.py" in line:
                sent.append(args)
        calls = []
        run = fake_run(calls, answer=answer)
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=run)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(sent), 1)
        self.assertEqual(findings.load(self.path)["owed"], {})

    def owe_two(self):
        """Files two stories whose board fields fail, and returns their issue numbers, which stay owed."""
        self.judged("skills/a.md:1", "scripts/b.py:2")
        self.assertEqual(self.file_all(lambda args, line: (1, "", "board refused") if "batch_project.py" in line else None), 1)
        return sorted(findings.load(self.path)["owed"])

    def test_an_archived_card_is_cleared_and_the_filing_is_recorded(self):
        archived = self.owe_two()[0]

        def answer(args, line):
            if "batch_project.py" in line:
                return 1, "batch_project: applied 1 field update(s) across 1 queued issue(s)\n", (
                    f"batch_project: dropped #{archived}: its card is archived, so it cannot be changed; "
                    "it cannot succeed, so it left the queue\n")
        self.assertEqual(self.file_all(answer), 0)
        self.assertEqual(findings.load(self.path)["owed"], {})

    def test_a_card_dropped_for_another_reason_keeps_its_story_owed(self):
        archived, other = self.owe_two()

        def answer(args, line):
            if "batch_project.py" in line:
                return 1, "", (f"batch_project: dropped #{archived}: its card is archived, so it cannot be changed; "
                               "it cannot succeed, so it left the queue\n"
                               f"batch_project: dropped #{other}: the config has no field; "
                               "it cannot succeed, so it left the queue\n")
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run([], answer=answer))
        self.assertEqual(code, 1)
        self.assertIn("did not set the fields", out)
        self.assertEqual(sorted(findings.load(self.path)["owed"]), sorted([archived, other]))

    def test_a_story_for_a_repo_with_a_mockup_folder_passes_the_new_story_check(self):
        found = [fnd("F1", "skills/a.md:1", "P1")]
        text = findings.body(1, found, ["skills/a.md"], target=str(self.target))
        with mock.patch.object(check_story_format.intake.gitfiles, "tracked_files", return_value=["docs/mockup/a.png"]):
            self.assertEqual(story_problems(text, self.target), [])

    def test_a_story_relates_to_an_open_story_on_its_file_and_creates_the_new_files_its_fix_names(self):
        (self.target / "skills").mkdir()
        (self.target / "skills" / "a.md").write_text("# a\n")
        findings.add(self.led, "skills", item(where="scripts/new.py:2", defect="no script"))
        findings.add(self.led, "skills", item(where="skills/a.md:1", defect="move to new file",
                                              fix="Move code to scripts/lib/new_part.py"))
        self.judged()
        open_stories = {77: {"title": "Edit a.md", "body": "Files area: skills/a.md\n"}}
        checks, posted, guards = [], [], []

        def answer(args, line):
            if "repo_name_guard.py" in line:
                guards.append(args)
            if "check_story_format.py" in line:
                text = Path(args[2]).read_text(encoding="utf-8")
                problems = (check_story_format.check_body(text, line_numbers=True, files=True, fit=True, new=True)
                            + check_story_format.plan_problems(text, self.target)
                            + check_story_format.overlap_problems(text, open_stories))
                checks.extend(problems)
                return int(bool(problems)), "".join(f"MISSING {part}. Fix: {fix}\n" for part, fix in problems), ""
            posted.extend(bodies(args))
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run([], answer=answer))
        self.assertEqual(code, 0, out)
        self.assertTrue(any("Open story #77" in part for part, _ in checks))
        self.assertFalse([part for part, _ in checks if "Open story" not in part])
        self.assertEqual([g[-2:] for g in guards], [["--repo", "acme/widgets"]] * 2)
        skill = next(b for b in posted if "Files area: skills/a.md, scripts/lib/new_part.py" in b)
        for part in ("Blocked by: none.", "Related: #77 (Files area overlaps)", "the open-story check at filing names #77",
                     "Creates: scripts/lib/new_part.py",
                     "Fit: no existing file fits scripts/lib/new_part.py, so the fix adds that file."):
            self.assertIn(part, skill)
        new = next(b for b in posted if "Files area: scripts/new.py" in b)
        self.assertIn("Creates: scripts/new.py", new)
        self.assertIn("Blocked by: none.", new)

    def test_a_finding_whose_words_name_another_repo_is_filed_with_another_repo_in_its_place(self):
        findings.add(self.led, "skills", item(where="skills/f.md:1", defect="olivercode counts wrong", evidence="copied from olivercode's table"))
        self.cross_all()
        confirm(self.led, "F1")
        findings.save(self.path, self.led)
        code, out, calls, posted = self.stories_run()
        self.assertEqual(code, 0, out)
        self.assertEqual(1, len(posted))
        self.assertIn("another repo", posted[0])
        self.assertNotIn("olivercode", posted[0].lower())
        self.assertTrue(any("title=another repo counts wrong" in a for c in calls for a in c))

    def test_a_story_the_format_check_names_only_on_a_later_run_is_written_again_and_names_it_as_related(self):
        (self.target / "skills").mkdir()
        (self.target / "skills" / "a.md").write_text("# a\n")
        findings.add(self.led, "skills", item(where="skills/a.md:1", defect="wrong count"))
        self.judged()
        open_stories = {77: {"title": "Edit a.md", "body": "Files area: skills/a.md\n"}}
        runs, posted = [], []

        def answer(args, line):
            if "check_story_format.py" in line:
                runs.append(line)
                if len(runs) == 2:  # the story filed a moment ago shows on GitHub's list only now
                    open_stories[88] = {"title": "Edit a.md again", "body": "Files area: skills/a.md\n"}
                problems = check_story_format.overlap_problems(Path(args[2]).read_text(encoding="utf-8"), open_stories)
                return int(bool(problems)), "".join(f"MISSING {part}. Fix: {fix}\n" for part, fix in problems), ""
            posted.extend(bodies(args))
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run([], answer=answer))
        self.assertEqual(code, 0, out)
        self.assertEqual((3, True), (len(runs), "Related: #77, #88" in posted[0]))

    def test_a_finding_in_removed_code_is_held_and_a_p0_there_is_patched(self):
        findings.add(self.led, "skills", item(where="skills/old.md:1", defect="stale guidance"))
        findings.add(self.led, "skills", item(where="skills/old.md:2", defect="miscounts a token"))
        self.cross_all()
        for f in self.led["findings"]:
            confirm(self.led, f["id"], "P0" if "miscounts" in f["defect"] else "P1")
        findings.save(self.path, self.led)
        design_file = write_design(self.tmp.name, [design_row()])
        posted, batches, calls = [], [], []
        base = fake_run(calls, answer=collect_bodies(posted))

        def run(args, cwd=None, input=None, env=None):
            if "batch_project.py" in " ".join(args) and input:
                batches.append(json.loads(input)["issues"])
            return base(args, cwd=cwd, input=input)

        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead",
                                 "--design", design_file, run=run)
        self.assertEqual(code, 0, out)
        led = findings.load(self.path)
        rewrite = led["rewrites"]["0"]
        held = [args for args in calls if "labels[]=held-in-backlog" in args]
        self.assertEqual(1, len(held))  # the deletion story alone is held; the P0 patch is not
        self.assertIn("POST", held[0])
        removed = next(b for b in posted if b.startswith("**Removed**"))
        self.assertIn("Files area: skills/old.md", removed)
        f1 = next(f for f in led["findings"] if f["defect"] == "stale guidance")
        f2 = next(f for f in led["findings"] if f["defect"] == "miscounts a token")
        self.assertEqual(f1["issue"], rewrite)
        self.assertIn(f"{f1['id']} held by rewrite #{rewrite}", out)
        self.assertNotEqual(f2["issue"], rewrite)
        patch = next(b for b in posted if f"Temporary: #{rewrite}" in b)
        self.assertIn("Files area: skills/old.md", patch)
        fields = {row["number"]: row["fields"] for batch in batches for row in batch}
        self.assertEqual(fields[rewrite]["status"], "Backlog")
        self.assertEqual(fields[f2["issue"]]["status"], "Ready")

    def test_a_design_row_larger_than_size_m_is_staged_as_an_epic_with_a_stage_0_story(self):
        self.cross_all()
        findings.save(self.path, self.led)
        (self.target / "skills").mkdir(exist_ok=True)
        (self.target / "skills" / "big.md").write_text("line\n" * 600)
        design_file = write_design(self.tmp.name, [design_row(files=["skills/big.md"], label="merge",
                                                              what="the big module.",
                                                              evidence="sweep.py finds three copies.",
                                                              replaces="the new module at skills/new.md.")])
        posted = []
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead",
                                 "--design", design_file, run=fake_run([], answer=collect_bodies(posted)))
        self.assertEqual(code, 0, out)
        led = findings.load(self.path)
        stage0 = led["rewrites"]["0"]
        epic_body = next(b for b in posted if "Work type: Epic." in b and "stages" in b)
        self.assertIn("Size: L", epic_body)
        stage0_body = next(b for b in posted if "I want stage 0 of" in b)
        self.assertIn("Files area: skills/big.md", stage0_body)
        self.assertIn(f"as a stage epic (L) and #{stage0}", out)

    def test_keep_rows_file_nothing_a_missing_key_is_named_and_a_rerun_reuses_the_stage_epic(self):
        self.cross_all()
        findings.save(self.path, self.led)
        (self.target / "skills").mkdir(exist_ok=True)
        (self.target / "skills" / "big.md").write_text("line\n" * 600)
        big = design_row(files=["skills/big.md"], label="merge", what="the big module.")
        args = ("stories", "--epic", "1", "--session", "lead")
        broken = write_design(self.tmp.name, [{"label": "keep"}, design_row(evidence="")])
        calls = []
        code, out = self.run_cli(*args, "--design", broken, run=fake_run(calls))
        self.assertEqual(code, 1)
        self.assertIn("design row 1 lacks evidence", out)
        self.assertNotIn("Traceback", out)
        self.assertFalse(any("POST" in c for c in calls))
        design_file = write_design(self.tmp.name, [{"label": "keep"}, big])
        posted, failing = [], [True]

        def stage0_fails_once(args, line):
            collect_bodies(posted)(args, line)
            if failing and any("I want stage 0 of" in b for b in bodies(args)):
                failing.clear()
                return 1, "", "boom"
        code, out = self.run_cli(*args, "--design", design_file, run=fake_run([], answer=stage0_fails_once))
        self.assertEqual(code, 1, out)
        self.assertIn("stage_epics", json.loads(Path(self.path).read_text()))
        code, out = self.run_cli(*args, "--design", design_file, run=fake_run([], answer=collect_bodies(posted)))
        self.assertEqual(code, 0, out)
        self.assertEqual(sum("Work type: Epic." in b for b in posted), 1)
        self.assertEqual(list(findings.load(self.path)["rewrites"]), ["1"])

    def test_a_full_epic_continues_under_one_part_2_epic_filed_once(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        epics, comments, links, posted = [], [], [], []

        def answer(args, line):
            if args == ["gh", "api", "repos/acme/widgets/issues/1"]:
                full = {"title": "Audit", "body": "Goal: fix it", "sub_issues_summary": {"total": 100}}
                return 0, json.dumps(full), ""
            if "title=Audit (part 2)" in args:
                epics.append(args)
                return 0, "500\n", ""
            if "/issues/1/comments" in line:
                comments.append(args)
            if "sub_issues" in line:
                links.append(args)
            posted.extend(bodies(args))
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run([], answer=answer))
        self.assertEqual(code, 0, out)
        self.assertEqual(len(epics), 1)
        self.assertTrue(any(a.startswith("body=Part 2 of #1, which holds") for a in epics[0]))
        self.assertEqual(len(comments), 1)
        self.assertIn("continue under #500.", comments[0][-1])
        self.assertEqual([c[4] for c in links], ["repos/acme/widgets/issues/500/sub_issues"] * 2)
        self.assertEqual(findings.load(self.path)["parts"], {"1": "500"})
        self.assertEqual(len(posted), 2)
        self.assertTrue(all("Epic: #500\n" in t for t in posted))

    def test_the_report_counts_the_script_rows_the_system_reader_was_not_given(self):
        rows = [f"old{i}.py: 2 lines" for i in range(findings.SYSTEM_ROWS + 3)]
        text = findings._cut_text({"route": "whole", "cut_checks": {"leftover scan": rows, "test mass": []}, "findings": []}, [])
        self.assertIn(f"3 of {findings.SYSTEM_ROWS + 3} script rows nobody judged", text)
        judged = {"map": {"looked_at": "the map's files", "found": ["a stale row"]}, "outcome": {"looked_at": "the live figure", "found": []}}
        self.assertEqual("- map: looked at the map's files; found a stale row\n- outcome: looked at the live figure; found nothing",
                         findings._judged_text({"judged": judged}))

    def test_the_read_step_is_refused_while_a_file_is_pending_and_recorded_once_none_is(self):
        self.led["steps"] = ["map", "outcome"]
        record = lambda: findings._record_step(self.led, "lead", "read")
        with mock.patch.object(findings.audit_ledger, "pending", lambda repo: ["a.py", "b.py"]):
            with self.assertRaisesRegex(findings.Refused, "a.py, b.py"):
                record()
        with mock.patch.object(findings.audit_ledger, "pending", lambda repo: []):
            record()
        self.assertEqual(self.led["steps"], ["map", "outcome", "read"])

    def set_steps(self, *steps):
        self.led["steps"] = list(steps)
        findings.save(self.path, self.led)

    def test_stories_and_report_full_refuse_until_the_ledger_records_the_steps_cut_pass_included(self):
        self.judged("skills/a.md:1")
        findings.file_issue(self.led, "lead", "F1", 900)
        self.set_steps()
        step = lambda name: self.run_cli("step", "--session", "lead", "--step", name)
        plan = lambda: self.run_cli("plan", "--session", "lead", "--from", write_plan(self.tmp.name, [plan_group(["F1"])]))
        stories = lambda: self.run_cli("stories", "--epic", "1", "--session", "lead")
        report = lambda **kw: self.run_cli("report", "--full", "--session", "lead", **kw)
        issues = [{"number": 900, "state": "OPEN", "stateReason": None}]
        code, out = stories()
        self.assertEqual((code, "map" in out), (1, True))
        self.assertEqual(step("read")[0], 1)  # out of order
        self.assertEqual(step("map")[0], 0)
        code, out = stories()
        self.assertEqual((code, "outcome" in out), (1, True))
        step("outcome")
        code, out = stories()
        self.assertEqual((code, "read" in out), (1, True))
        step("read")
        code, out = stories()
        self.assertEqual((code, "verify" in out), (1, True))  # the checkers judge the findings before the cut pass
        step("verify")  # no finding to judge here, so the step records
        code, out = stories()
        self.assertEqual((code, "cut" in out), (1, True))  # filing before the cut pass is refused
        self.assertEqual(step("cut")[0], 1)  # the bare command records nothing
        short = Path(self.tmp.name) / "short.json"
        short.write_text(json.dumps({c: [] for c in findings.CUT_CHECKS if c != "dead code"}))
        code, out = self.run_cli("step", "--session", "lead", "--step", "cut", "--from", str(short))
        self.assertEqual((code, "dead code" in out), (1, True))  # a check with no result is named
        cut = write_cut(self.tmp.name)
        self.assertEqual(self.run_cli("step", "--session", "lead", "--step", "cut", "--from", cut)[0], 0)
        self.assertIsInstance(findings.load(self.path)["start_lines"], int)
        code, out = report()
        self.assertEqual((code, "screens" in out), (1, True))  # filing before the screens step is refused
        code, out = step("screens")  # a target with no app passes the step and says so
        self.assertEqual((code, "App not opened" in out), (0, True))
        code, out = report()
        self.assertEqual((code, "system" in out), (1, True))  # filing before the system step is refused
        self.assertEqual(step("system")[0], 1)  # only audit.py run records it, after its reader
        led = findings.load(self.path)
        findings.save(self.path, {**led, "steps": [*led["steps"], "system"]})
        code, out = report()
        self.assertEqual((code, "plan" in out), (1, True))  # filing before the plan step is refused
        self.assertEqual(step("plan")[0], 1)  # the bare step command carries no data, so it is refused too
        self.assertEqual(plan()[0], 0)
        code, out = report()
        self.assertEqual((code, "file" in out), (1, True))
        step("file")
        code, out = report(run=fake_run([], issues))
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("steps: map ok, outcome ok, read ok, verify ok, cut ok, screens ok, system ok, plan ok, file ok, report ok"))

    def test_the_raw_file_command_also_refuses_until_the_ledger_records_read_the_cut_pass_and_the_plan(self):
        self.judged("skills/a.md:1")
        fid = self.led["findings"][0]["id"]
        self.set_steps("map")
        code, out = self.run_cli("file", "--session", "lead", "--id", fid, "--issue", "900")
        self.assertEqual(code, 1)
        self.assertIn("outcome", out)
        self.set_steps("map", "outcome")
        code, out = self.run_cli("file", "--session", "lead", "--id", fid, "--issue", "900")
        self.assertIn("read", out)
        self.set_steps("map", "outcome", "read", "verify")
        code, out = self.run_cli("file", "--session", "lead", "--id", fid, "--issue", "900")
        self.assertEqual((code, "cut" in out), (1, True))
        self.set_steps("map", "outcome", "read", "verify", "cut", "screens", "system")
        code, out = self.run_cli("file", "--session", "lead", "--id", fid, "--issue", "900")
        self.assertEqual((code, "plan" in out), (1, True))  # a filing that skips the plan returns to patch stories
        plan_file = write_plan(self.tmp.name, [plan_group([fid])])
        self.assertEqual(self.run_cli("plan", "--session", "lead", "--from", plan_file)[0], 0)
        code, out = self.run_cli("file", "--session", "lead", "--id", fid, "--issue", "900")
        self.assertEqual(code, 0, out)

    def test_plan_record_validates_each_group_and_only_it_can_record_the_step(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        fs = self.led["findings"]
        before_cut = ["map", "outcome", "read", "verify"]
        self.set_steps(*before_cut)
        self.assertRefused(findings.plan_record, self.led, "lead", [plan_group([fs[0]["id"]])])  # cut pass unrecorded
        self.assertNotIn("plan", self.led)
        self.set_steps("map", "outcome", "read", "verify", "cut", "screens", "system")
        for bad in ([{"ids": [fs[0]["id"]]}], [plan_group(["F9"])], [plan_group([fs[0]["id"]], priority="P9")]):
            self.assertRefused(findings.plan_record, self.led, "lead", bad)
        self.assertEqual(findings.plan_record(self.led, "lead", [plan_group([fs[0]["id"]])]), 1)
        self.assertEqual(self.led["plan"]["groups"][0]["ids"], [fs[0]["id"]])
        self.assertIn("plan", self.led["steps"])
        steps = list(self.led["steps"])
        self.assertRefused(findings.plan_record, self.led, "lead", [plan_group([fs[1]["id"]]), plan_group([fs[0]["id"]])])
        self.assertEqual([g["ids"] for g in self.led["plan"]["groups"]], [[fs[0]["id"]]])  # a refused call changes no group
        self.assertEqual(findings.plan_record(self.led, "lead", [plan_group([fs[1]["id"]])]), 1)  # a later pass adds its group
        self.assertEqual([g["ids"] for g in self.led["plan"]["groups"]], [[fs[0]["id"]], [fs[1]["id"]]])
        self.assertEqual(self.led["steps"], steps)  # the step is recorded once
        findings.save(self.path, self.led)
        code, out = self.run_cli("step", "--session", "lead", "--step", "plan")
        self.assertEqual(code, 1)
        self.assertIn("findings.py LEDGER plan", out)

    def test_a_resumed_chat_with_no_open_audit_is_gated_the_same_way(self):
        self.judged("skills/a.md:1")
        self.set_steps("map")
        self.assertFalse(audit.is_open("resumed"))
        code, out = self.run_cli("stories", "--epic", "1", "--session", "resumed")
        self.assertEqual((code, "outcome" in out), (1, True))

    def test_a_docs_route_files_with_no_cut_pass(self):
        self.judged("skills/a.md:1")
        self.led["route"] = "docs"
        self.set_steps("map", "read", "verify")
        code, out = self.run_cli("stories", "--epic", "1", "--session", "lead", run=fake_run([]))
        self.assertEqual(code, 0, out)

    def test_the_report_states_the_cut_pass_start_expected_count_and_each_cut_with_its_story(self):
        findings.add(self.led, "skills", item(where="skills/a.md:1", lens="leftovers", defect="old copy",
                                              fix="removes 30 lines of it", evidence="sweep.py finds the copy"))
        self.cross_all()
        confirm(self.led, "F1")
        findings.file_issue(self.led, "lead", "F1", 900)
        self.set_steps("map", "outcome", "read", "verify")
        cut = write_cut(self.tmp.name, **{"dead code": ["old.py: no caller"]})
        self.assertEqual(self.run_cli("step", "--session", "lead", "--step", "cut", "--from", cut)[0], 0)
        self.assertEqual(self.run_cli("step", "--session", "lead", "--step", "screens")[0], 0)
        led = findings.load(self.path)
        findings.save(self.path, {**led, "steps": [*led["steps"], "system"]})
        plan_file = write_plan(self.tmp.name, [plan_group(["F1"])])
        self.assertEqual(self.run_cli("plan", "--session", "lead", "--from", plan_file)[0], 0)
        self.assertEqual(self.run_cli("step", "--session", "lead", "--step", "file")[0], 0)
        issues = [{"number": 900, "state": "OPEN", "stateReason": None}]
        code, out = self.run_cli("report", "--full", "--session", "lead", run=fake_run([], issues))
        self.assertEqual(code, 0, out)
        start = findings.load(self.path)["start_lines"]
        self.assertIn(f"Lines at the start: {start}. Expected once the confirmed cuts land: {start - 30}.", out)
        self.assertIn("| Cut old copy | sweep.py finds the copy | removes 30 lines of it | #900 |", out)
        self.assertIn("- dead code: old.py: no caller", out)
        self.assertIn("- usage: checked, nothing found", out)  # a check with no finding is named
        led = findings.load(self.path)
        led["route"] = "docs"
        self.assertIn("The full cut pass did not run", findings._cut_text(led, []))
        led.update(route="cut", steps=["cut", "file"])
        findings.save(self.path, led)
        code, out = self.run_cli("report", "--full", "--session", "lead", run=fake_run([], issues))
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("steps: cut ok, file ok, report ok"))  # a cut route owes no unread file
        self.assertNotIn("full cut pass did not run", out)
        record = {"opened": True, "gap": "", "screens": ["/"], "pressed": 2, "left": ["Later"], "no_line": ["Open"], "comparison": "",
                  "wrong": [{"screen": "/", "control": "Save", "what": "line `Save button downloads a file`, effect change"}]}
        led.update(route="screens", steps=["screens", "file"], screens=record)
        findings.save(self.path, led)
        with mock.patch.object(audit_ledger, "pending", return_value=["a.md"]):  # a file changed after the screens route's read: the route closes and names it
            code, out = self.run_cli("report", "--full", "--session", "lead", run=fake_run([], issues))
            self.assertEqual(code, 0, out)
            for part in ("steps: screens ok, file ok, report ok", "## Screens", "| / | `Save` | line `Save button downloads a file`, effect change |",
                         "Left unpressed: `Later`", "No line: `Open`", "Drawing comparison: passed"):
                self.assertIn(part, out)
            led.update(route="whole", steps=list(audit.route_steps("whole")))
            findings.save(self.path, led)
            code, out = self.run_cli("report", "--full", "--session", "lead", run=fake_run([], issues))
            self.assertEqual((code, "Changed since the read, listed for the next audit: a.md." in out), (0, True), out)

    def test_report_names_each_finding_changed_file_and_large_test_area_and_final_drops_the_ledger(self):
        self.judged("skills/a.md:1", "scripts/b.py:2")
        self.led["findings"][0]["defect"] = "a | b\nc"
        findings.file_issue(self.led, "lead", "F1", 900)
        findings.file_issue(self.led, "lead", "F2", 0, "a rewrite answers it")
        findings.save(self.path, self.led)
        issues = [{"number": 900, "state": "OPEN", "stateReason": None}]
        (self.target / "x.md").write_text("1\n2\n")
        (self.target / "y.py").write_text("1\n2\n3\n")
        big = lambda args, line: (0, "test\ttests/test_big.py\t400\t9\t90\t0\t0\t3\n", "") if "cut_measure.py" in line else None
        full = ("report", "--full", "--session", "lead")
        with mock.patch.object(audit_ledger, "pending", return_value=["x.md", "y.py"]):
            (self.target / "docs" / "SYSTEM-MAP.md").write_text(architecture_text(omit=("Measure",)))
            code, out = self.run_cli(*full, run=fake_run([], issues, big))
            self.assertEqual(code, 1, out)
            self.assertIn("Architecture section lacks Measure", out)
            (self.target / "docs" / "SYSTEM-MAP.md").write_text(architecture_text(Today="the read today"))
            code, out = self.run_cli(*full, run=fake_run([], issues, big))
            self.assertEqual(code, 0, out)
            self.assertIn("| #900 | P1 | XS | Open | skills/a.md:1 | a \\| b c |", out)
            self.assertIn("Dropped: a rewrite answers it", out)
            self.assertIn("Changed since the read, listed for the next audit: x.md, y.py.", out)
            self.assertIn("- tests/test_big.py: 400 lines, 90 repeated", out)
            self.assertIn("the read today", out)
            self.assertIn("report: complete.", out)
            self.assertTrue(Path(self.path).exists())
            crashed = lambda args, line: (1, "", "Traceback") if "cut_measure.py" in line else None
            self.assertEqual(1, self.run_cli(*full, run=fake_run([], issues, crashed))[0])
        code, out = self.run_cli(*full, run=fake_run([], issues, big))
        self.assertIn("report: complete.", out)
        self.assertTrue(Path(self.path).exists(), "the report keeps the ledger")

    def test_a_story_of_four_findings_that_save_few_lines_is_one_size_in_the_report_and_the_filing(self):
        for n in range(4):
            findings.add(self.led, "skills", item(where=f"s{n}.md:1", defect=f"gap {n}"))
            confirm(self.led, f"F{n + 1}")
        four = self.led["findings"]
        self.assertEqual("XS", findings._size(four))
        self.assertIn("| #900 | P1 | XS | Open |", "\n".join(findings._stories({900: four}, {900: "Open"})))

    def test_a_report_with_no_finding_says_what_was_checked(self):
        self.cross_all()
        findings.save(self.path, self.led)
        code, out = self.run_cli("report", "--full", "--session", "lead")
        self.assertEqual(code, 0, out)
        self.assertIn("Checked, nothing found across the twelve lenses and test necessity", out)
        self.assertIn("skills, scripts", out)
        # a changes audit ends with no architecture section; a whole one on a code target is refused without it
        (self.target / "app.py").write_text("x = 1\n")
        with mock.patch.object(audit_ledger, "pending", return_value=[]):
            for route, code, text in (("changes", 0, "Skipped: only the whole-target route judges the architecture."),
                                      ("whole", 1, "Architecture section not written")):
                self.led["route"] = route
                findings.save(self.path, self.led)
                got, out = self.run_cli("report", "--full", "--session", "lead")
                self.assertEqual(got, code, out)
                self.assertIn(text, out)
                self.assertEqual("report: complete." in out, code == 0)
        self.assertIn("Architecture: not written. Missing:", findings.report_full(self.led, "lead", str(self.target), unattended=True)[0])  # nobody is there to write it
