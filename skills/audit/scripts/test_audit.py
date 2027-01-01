import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import audit
import failure_log
import findings
from lib import agent_loop


class AuditDriver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.dict("os.environ", {"OLIVERCODE_HOME": self.tmp.name}))

    def test_a_closed_or_unopened_session_has_nothing_due_or_missing(self):
        self.assertIsNone(audit.due("s1"))
        self.assertEqual(audit.missing("s1"), [])
        self.assertFalse(audit.is_open("s1"))

    def test_each_step_runs_in_order_and_an_out_of_order_or_unknown_step_is_refused(self):
        audit.open_audit("s1")
        self.assertEqual(audit.STEPS, ("map", "read", "file", "report"))
        for bad in ("file", "not-a-step"):
            with self.assertRaises(audit.Refused):
                audit.mark("s1", bad)
        for step in audit.STEPS:
            self.assertEqual(audit.due("s1"), step)
            audit.mark("s1", step)
            audit.open_audit("s1")  # a second trigger does not reset progress
        self.assertIsNone(audit.due("s1"))
        with self.assertRaises(audit.Refused):
            audit.mark("s1", "map")

    def test_require_refuses_the_first_missing_step_and_names_the_cut_pass_on_the_whole_route(self):
        with self.assertRaisesRegex(audit.Refused, "'outcome'"):
            audit.require(["map"], "file")
        with self.assertRaisesRegex(audit.Refused, "'read'"):
            audit.require(["map", "outcome"], "file")
        with self.assertRaisesRegex(audit.Refused, "'verify'"):
            audit.require(["map", "outcome", "read"], "file")  # a filing that skips the checkers files unjudged findings
        with self.assertRaisesRegex(audit.Refused, "cut pass"):
            audit.require(["map", "outcome", "read", "verify"], "file")
        with self.assertRaisesRegex(audit.Refused, "'screens'"):
            audit.require(["map", "outcome", "read", "verify", "cut"], "file")  # a full audit that skips the screens hides them
        with self.assertRaisesRegex(audit.Refused, "'system'"):
            audit.require(["map", "outcome", "read", "verify", "cut", "screens"], "file")  # a filing that skips the system reader misses a fault no file shows
        with self.assertRaisesRegex(audit.Refused, "plan step"):
            audit.require(["map", "outcome", "read", "verify", "cut", "screens", "system"], "file")  # a filing that skips the plan returns to patch stories
        audit.require(["map", "outcome", "read", "verify", "cut", "screens", "system", "plan"], "file")  # passes once the plan is recorded
        audit.require(["map", "outcome", "read", "verify", "cut", "screens", "plan"], "file")  # a record from before the system step is still read

    def test_a_route_with_no_cut_pass_is_not_asked_for_one(self):
        audit.require(["map", "read", "verify"], "file", "docs")  # an old record of the docs route still reads
        for route in ("docs", "security"):
            self.assertEqual(audit.route_steps(route), ("map", "read", "verify", "file", "report"))
        self.assertEqual(audit.main(["audit.py", "run", "x", "--session", "s", "--focus", "speed"]), 1)  # an unknown focus is refused
        self.assertEqual(audit.route_steps("cut"), ("cut", "file", "report"))
        self.assertEqual(audit.route_steps("screens"), ("screens", "file", "report"))

    def test_missing_names_the_steps_left(self):
        audit.open_audit("s1")
        audit.mark("s1", "map")
        self.assertEqual(audit.missing("s1"), ["read", "file", "report"])

    def test_steps_line_lists_each_step_of_the_route_and_whether_it_ran(self):
        self.assertEqual(audit.steps_line(["map"]),
                         "steps: map ok, outcome pending, read pending, verify pending, cut pending, screens pending, system pending, plan pending, file pending, report pending")
        self.assertEqual(audit.steps_line(["map"], "docs"), "steps: map ok, read pending, verify pending, file pending, report pending")

    def test_close_stops_mark_and_leaves_the_audit_recorded_closed(self):
        audit.open_audit("s1")
        audit.close("s1")
        self.assertFalse(audit.is_open("s1"))
        with self.assertRaises(audit.Refused):
            audit.mark("s1", "map")
        self.assertEqual(audit.missing("s1"), [])


KEY = "sk-" + "a1B2c3D4" * 5


def finding(evidence="wc -l a.py"):
    return {"lens": "Accuracy", "priority": "P1", "where": "a.py:1", "defect": "a bug", "evidence": evidence, "fix": "correct it"}


class RunBase(unittest.TestCase):
    """audit.run with the model, the machine's load and the file ledger stood in for, so no git or claude runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.dict("os.environ", {"OLIVERCODE_HOME": self.tmp.name}))
        self.target = Path(self.tmp.name) / "repo"
        (self.target / "docs").mkdir(parents=True)
        (self.target / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r"}))
        self.dirty, self.emptied = set(), []
        self.marked, self.prompts, self.reply = [], [], {"code": 0, "cost_usd": 0.5, "structured": {"findings": [], "unread": []}}
        self.enterContext(mock.patch.object(audit.audit_ledger, "batches", lambda repo, size: [([f], 1) for f in ("a.py", "b.py") if f not in self.marked]))
        self.enterContext(mock.patch.object(audit.audit_ledger, "blobs", lambda repo: {}))  # the target is no git repo
        self.enterContext(mock.patch.object(audit.audit_ledger, "pending", lambda repo: [f for f in ("a.py", "b.py") if f not in self.marked]))
        self.enterContext(mock.patch.object(audit.audit_ledger, "mark", lambda repo, paths: self.marked.extend(p for p in paths if p not in self.dirty)))
        self.enterContext(mock.patch.object(audit.audit_ledger, "unmarkable", lambda repo, paths: {p: "it has an uncommitted change" for p in paths if p in self.dirty}))
        self.enterContext(mock.patch.object(audit.audit_ledger, "write_ledger", lambda repo, entries: (self.emptied.append(1), self.marked.clear())))
        self.enterContext(mock.patch.object(audit.load_guard, "advice", lambda load, cores: (1, True)))
        self.enterContext(mock.patch.object(audit.load_guard, "audit_reader_limit", lambda: 1))
        self.enterContext(mock.patch("lib.model.run_cli", lambda prompt, *a, **k: self.prompts.append(prompt) or self.reply))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def run_audit(self, session="s1", stop=lambda: ""):
        return audit.run(self.target, session, stop=stop)


class ReadCommand(RunBase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(audit, "_whole", lambda *a: None))  # the steps after verify are SystemStep's

    def test_a_read_that_stopped_after_its_first_batch_starts_one_reader_for_the_second(self):
        stops = iter(["", "the limit"])
        _, _, left = self.run_audit(stop=lambda: next(stops))
        self.assertEqual(({"b.py": "the limit"}, ["a.py"], 1), (left, self.marked, len(self.prompts)))
        self.prompts.clear()
        self.run_audit()
        self.assertEqual((["a.py", "b.py"], 1), (self.marked, len(self.prompts)))
        self.assertIn("b.py", self.prompts[0])
        self.assertNotIn("a.py", self.prompts[0])

    def test_a_reader_costs_one_run_log_row_that_no_story_limit_counts_and_a_secret_is_not_saved(self):
        self.marked.append("b.py")  # one batch is pending
        self.reply = {**self.reply, "structured": {"findings": [finding(f"a.py holds {KEY}")], "unread": []}}
        before = dict(agent_loop.SPEND)
        path, led, left = self.run_audit()
        rows = [json.loads(line) for line in (failure_log.home() / "run-log.jsonl").read_text().splitlines()]
        self.assertEqual([(0.5, True)] * 2, [(r["cost_usd"], r["audit"]) for r in rows])  # the reader's and the checker's
        self.assertEqual((before, {}), (agent_loop.SPEND, left))
        self.assertNotIn(KEY[:10], Path(path).read_text())
        self.assertIn("quotes a secret", led["findings"][0]["evidence"])

    def test_a_run_whose_limit_is_used_up_starts_no_reader_and_leaves_every_file_pending(self):
        _, _, left = self.run_audit(stop=lambda: "the spending cap was reached")
        self.assertEqual(({"a.py", "b.py"}, [], []), (set(left), self.marked, self.prompts))

    def test_a_finished_audit_is_kept_under_a_dated_name_and_the_new_one_starts_at_f1(self):
        path = findings.ledger_path(self.target)
        led = findings.start(str(path), str(self.target), "s1", ["b1"])
        led["steps"].append("report")
        findings.add(led, "b1", finding())
        findings.save(str(path), led)
        self.marked.append("b.py")  # one batch is pending
        self.reply = {**self.reply, "structured": {"findings": [finding()], "unread": []}}
        _, new, _ = self.run_audit()
        self.assertEqual((["F1"], 1), ([f["id"] for f in new["findings"]], len(list(path.parent.glob("AUDIT-FINDINGS-*.json")))))

    def test_a_ledger_from_before_the_steps_is_kept_under_a_dated_name_and_a_new_audit_starts(self):
        path = self.ledger({})
        old = json.loads(path.read_text())
        del old["steps"], old["route"]
        findings.save(str(path), old)
        _, new, _ = self.run_audit("s2")
        kept = list(path.parent.glob("AUDIT-FINDINGS-*.json"))
        self.assertEqual(("s2", 1, ["F1"]), (new["coordinator"], len(kept), [f["id"] for f in json.loads(kept[0].read_text())["findings"]]))

    def test_an_open_audit_of_another_session_is_refused_with_that_sessions_name(self):
        findings.start(str(findings.ledger_path(self.target)), str(self.target), "chat-1", ["b1"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = audit.main(["audit.py", "run", str(self.target), "--session", "chat-2"])
        self.assertEqual((1, []), (code, self.prompts))
        self.assertIn("chat-1", out.getvalue())

    def ledger(self, *items):
        """A ledger of the target with one chunk holding ITEMS, its read step done and no verdict yet."""
        path = findings.ledger_path(self.target)
        led = findings.start(str(path), str(self.target), "s1", ["b1"])
        for item in items:
            findings.add(led, "b1", {**finding(), **item})
        findings.done(led, "b1")
        led["steps"] += ["map", "outcome", "read"]
        findings.save(str(path), led)
        return path

    def test_a_checker_that_answers_for_two_of_three_leaves_the_third_unjudged_and_the_step_unrecorded(self):
        path = self.ledger({"defect": "bug one"}, {"defect": "bug two"}, {"defect": "bug three"})
        self.reply = {**self.reply, "structured": {"verdicts": [
            {"id": "F1", "status": "confirmed", "priority": "P1", "evidence": f"a.py holds {KEY}"},  # a secret the checker quotes is withheld
            {"id": "F2", "status": "rejected"}]}}
        unjudged = audit.verify(self.target, str(path), "s1")
        led = findings.load(str(path))
        self.assertEqual((["F3"], ["confirmed", "rejected", None], False, 1), (
            unjudged, [(f.get("verdict") or {}).get("status") for f in led["findings"]], "verify" in led["steps"], len(self.prompts)))
        self.assertNotIn(KEY, path.read_text())

    def test_a_rejected_finding_on_an_unchanged_file_is_left_out_when_a_later_audit_reports_it_again(self):
        led = findings.start(str(findings.ledger_path(self.target)), str(self.target), "s1", ["b1"])
        (self.target / "docs" / "AUDITED.txt").write_text("# rejected h1 a.py :: the count is wrong\n")
        claim = {**finding(), "defect": "The count is wrong!"}
        with mock.patch.object(audit.audit_ledger, "blobs", lambda repo: {"a.py": "h1"}):
            left_out = findings.add(led, "b1", claim)
        with mock.patch.object(audit.audit_ledger, "blobs", lambda repo: {"a.py": "h2"}):  # the file changed since the rejection
            filed = findings.add(led, "b1", claim)
        self.assertEqual((None, "F1", ["F1"]), (left_out, filed, [f["id"] for f in led["findings"]]))

    def test_a_confirmed_finding_that_deletes_is_owner_gated_and_one_about_a_leaked_secret_is_security(self):
        path = self.ledger({"defect": "dead helper", "fix": "Delete the unused helper"},
                           {"defect": "a leaked secret in the config", "fix": "move it to the environment"})
        led = findings.load(str(path))
        for fid in ("F1", "F2"):
            findings.verdict(led, "s1", fid, "checker", "confirmed", "P1", evidence="read it")
        self.assertEqual(["owner", "security"], [f["verdict"]["gate"] for f in led["findings"]])

    def test_a_test_cut_with_no_failing_run_is_recorded_unproven_with_what_is_missing(self):
        path = self.ledger({"lens": "test necessity", "where": "tests/test_a.py:9", "defect": "duplicate test",
                            "fix": "Remove test_dup", "red": "tests/test_a.py::test_keep"})
        led = findings.load(str(path))
        findings.verdict(led, "s1", "F1", "checker", "confirmed", "P1", evidence="same assertion as test_keep")
        row = led["findings"][0]
        self.assertEqual(("unproven", None), (row["verdict"]["status"], row["priority"]))
        self.assertIn("tests/test_a.py::test_keep", row["verdict"]["blocker"])

    def test_a_restart_after_the_read_step_starts_no_reader_and_the_files_changed_since_are_listed_for_the_next_audit(self):
        self.ledger()  # the map, outcome and read steps ran, and a.py and b.py changed since
        for everything in (False, True):
            _, led, left = audit.run(self.target, "s1", everything=everything)
            self.assertEqual(({}, [], [], ["map", "outcome", "read", "verify"]), (left, self.prompts, self.emptied, led["steps"]))
        with mock.patch.object(findings, "_architecture", lambda *a: ""):
            text, unread = findings.report_full(led, "s1", str(self.target))
        self.assertEqual(([], True), (unread, "Changed since the read, listed for the next audit: a.py, b.py." in text))


class KeepsWhatItFinds(RunBase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(audit, "_whole", lambda *a: None))

    def test_a_finding_the_record_refuses_is_kept_whole_with_its_reason_and_the_five_others_are_saved(self):
        self.marked.append("b.py")  # one batch is pending
        bad = {**finding(), "lens": "3 Accuracy", "priority": "P3"}
        self.reply = {**self.reply, "structured": {"findings": [finding() for _ in range(5)] + [bad], "unread": []}}
        _, led, left = self.run_audit()
        self.assertEqual((5, {}, ["b.py", "a.py"]), (len(led["findings"]), left, self.marked))
        (kept,) = led["unsaved"]
        self.assertEqual(bad, kept["finding"])
        self.assertIn("priority 'P3'", kept["reason"])

    def test_an_unread_file_a_failed_reader_an_outside_name_and_a_dirty_file_are_named_and_the_findings_that_came_back_are_saved(self):
        self.dirty = {"a.py"}
        self.reply = {**self.reply, "structured": {"findings": [finding()], "unread": ["c.py"]}}  # c.py is in no batch
        _, led, left = self.run_audit()
        self.assertEqual((2, {"a.py": "it named an unread file outside its batch", "b.py": "it named an unread file outside its batch"}, []), (len(led["findings"]), left, self.marked))
        self.reply = {**self.reply, "structured": {"findings": [finding()], "unread": []}}
        _, led, left = self.run_audit()
        self.assertEqual(({"a.py": "it has an uncommitted change"}, ["b.py"]), (left, self.marked))

    def test_everything_empties_the_file_lines_once_for_each_audit_and_a_run_after_a_stop_reads_only_what_was_left(self):
        stops = iter(["", "the limit"])
        self.marked.append("a.py")  # read by an earlier audit
        _, _, left = audit.run(self.target, "s1", stop=lambda: next(stops), everything=True)
        self.assertEqual(({"b.py": "the limit"}, ["a.py"], 1), (left, self.marked, len(self.emptied)))  # the emptied record was read again from a.py
        self.prompts.clear()
        audit.run(self.target, "s1", everything=True)
        self.assertEqual((["a.py", "b.py"], 1, 1), (self.marked, len(self.emptied), len(self.prompts)))
        self.assertTrue(findings.load(str(findings.ledger_path(self.target)))["everything"])


def judged():
    """A system reader's `judged` reply with a result for every check in findings.SYSTEM_CHECKS."""
    return [{"check": c, "looked_at": f"{c} of the target", "found": []} for c in findings.SYSTEM_CHECKS]


class SystemStep(RunBase):
    """The whole-target route's steps after the read, with the scripts and the app stood in for."""

    def setUp(self):
        super().setUp()
        (self.target / "docs" / "SYSTEM-MAP.md").write_text("MAP-TEXT")
        self.enterContext(mock.patch.object(audit, "_cut_results", lambda target: {c: [] for c in findings.SCRIPT_CHECKS}))
        self.system_reply = {"code": 0, "cost_usd": 0.1, "structured": {"findings": [], "unread": [], "judged": judged()}}
        self.enterContext(mock.patch("lib.model.run_cli", self.answer))

    def answer(self, prompt, *a, **k):
        self.prompts.append(prompt)
        if prompt.startswith("You are checking"):
            return {"code": 0, "structured": {"verdicts": [{"id": f"F{i}", "status": "confirmed", "priority": "P1", "evidence": "read it"} for i in range(1, 6)]}}
        return self.system_reply if "judging" in prompt else self.reply

    def system_prompts(self):
        return [p for p in self.prompts if "judging" in p]

    def test_one_reader_gets_the_findings_the_map_and_the_goal_and_a_checker_judges_what_it_finds(self):
        (self.target / "docs" / "PRODUCT.md").write_text("GOAL-TEXT")
        first = {**finding(), "defect": "seen by a slice"}
        self.reply = {**self.reply, "structured": {"findings": [first], "unread": []}}
        self.system_reply = {**self.system_reply, "structured": {"findings": [{**finding(), "defect": "seen across slices"}], "unread": [], "judged": judged()}}
        _, led, _ = self.run_audit()
        (prompt,) = self.system_prompts()
        self.assertTrue(all(t in prompt for t in ("F1: seen by a slice", "MAP-TEXT", "GOAL-TEXT", "screenApp", "references/cut.md", "usage")))
        self.assertEqual((["map", "outcome", "read", "verify", "cut", "screens", "system"], 3), (led["steps"], len(led["findings"])))
        self.assertEqual((set(findings.SYSTEM_CHECKS), set(findings.CUT_CHECKS) - set(findings.SCRIPT_CHECKS)),
                         (set(led["judged"]), set(led["cut_checks"]) - set(findings.SCRIPT_CHECKS)))  # every result is kept, the cut ones in their cut checks
        self.assertEqual((False, True), (led["screens"]["opened"], "screenApp" in led["screens"]["gap"]))  # no app: the reason is recorded and the audit went on
        self.assertTrue(self.prompts[-1].startswith("You are checking") and all(f["verdict"] for f in led["findings"]))

    def test_no_system_reader_starts_while_a_file_is_pending(self):
        stops = iter(["", "the limit"])
        _, led, left = self.run_audit(stop=lambda: next(stops))
        self.assertEqual(([], ["b.py"], ["map", "outcome"]), (self.system_prompts(), list(left), led["steps"]))

    def run_main(self):
        """audit.main's exit code, the ledger and the printed text of one whole run."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = audit.main(["audit.py", "run", str(self.target), "--session", "s1"])
        return code, findings.load(str(findings.ledger_path(self.target))), out.getvalue()

    def test_a_reply_that_leaves_a_check_out_records_no_system_step_and_names_the_check(self):
        self.system_reply = {**self.system_reply, "structured": {"findings": [], "unread": [], "judged": [j for j in judged() if j["check"] != "dead code"]}}
        code, led, text = self.run_main()
        self.assertEqual((1, False), (code, "system" in led["steps"]))
        self.assertIn("no result for dead code", text)

    def test_a_system_reader_that_ends_with_an_error_exits_1_and_records_nothing(self):
        self.system_reply = {"code": 1, "structured": None}
        code, led, text = self.run_main()
        self.assertEqual((1, False, True), (code, "system" in led["steps"], "screens" in led["steps"]))
        self.assertIn("REFUSED", text)


    def test_an_unattended_audit_reaches_its_report_in_each_of_the_cases_that_stopped_it(self):
        """run, file_findings and report_full together, with only the model and GitHub stood in for: each step passed alone, and the faults sat between them."""
        (self.target / "app.py").write_text("x = 1\n")
        self.enterContext(mock.patch.object(findings, "tracked", lambda target: ["app.py"]))
        self.enterContext(mock.patch.object(findings, "_large_tests", lambda target: []))
        self.enterContext(mock.patch.object(findings, "audit_epic", lambda *a: "1"))
        self.enterContext(mock.patch.object(findings, "stories", lambda *a: None))
        self.enterContext(mock.patch.object(findings, "_issues", lambda repo, fields: [{"number": 900, "state": "OPEN", "stateReason": None}]))
        self.enterContext(mock.patch("lib.open_issues.fetch", lambda repo: [{"number": 900, "title": "held", "body": ""}]))
        self.reply = {**self.reply, "structured": {"findings": [finding()], "unread": []}}
        checks = []

        def answer(prompt, *a, **k):
            if prompt.startswith("You are planning"):
                return {"code": 0, "structured": {"groups": [], "covered": [{"id": "F1", "story": 900}]}}
            if prompt.startswith("You are checking") and not checks:
                checks.append(1)  # the first check of the run fails
                return {"code": 1, "structured": None} if self.fail_once else self.answer(prompt)
            return self.answer(prompt)
        self.enterContext(mock.patch("lib.model.run_cli", answer))
        hit = {"code": 1, "text": "You've hit your session limit", "stderr": ""}
        for name, fail_once, readers, reply, steps in (
                ("a checker fails once", True, 1, None, ["map", "outcome", "read", "verify", "cut", "screens", "system"]),
                ("a busy computer", False, 0, None, ["map", "outcome", "read", "verify", "cut", "screens", "system"]),
                ("a usage limit", False, 1, hit, ["map", "outcome"])):
            with self.subTest(name):
                findings.ledger_path(self.target).unlink(missing_ok=True)
                checks.clear(), self.marked.clear(), self.prompts.clear()
                self.fail_once = fail_once
                self.enterContext(mock.patch.object(audit.load_guard, "advice", lambda load, cores, n=readers: (n, bool(n))))
                self.reply = reply or {**self.reply, "structured": {"findings": [finding()], "unread": []}}
                path, led, left = self.run_audit()
                self.assertEqual(steps, led["steps"])
                if reply:
                    self.assertEqual((1, "Claude usage limit reached"), (len(self.prompts), audit.limit["reason"]))
                    self.assertIn("usage limit", left["a.py"] + left["b.py"])
                    continue
                audit.file_findings(str(self.target), str(path), "s1")
                text, unread = findings.report_full(findings.load(path), "s1", str(self.target), unattended=True)
                self.assertEqual(([], True, True), (unread, "| #900 |" in text, "Architecture: not written" in text))
