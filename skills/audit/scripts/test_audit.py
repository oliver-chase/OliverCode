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
        with self.assertRaisesRegex(audit.Refused, "cut pass"):
            audit.require(["map", "outcome", "read"], "file")
        with self.assertRaisesRegex(audit.Refused, "'screens'"):
            audit.require(["map", "outcome", "read", "cut"], "file")  # a full audit that skips the screens hides them
        with self.assertRaisesRegex(audit.Refused, "plan step"):
            audit.require(["map", "outcome", "read", "cut", "screens"], "file")  # a filing that skips the plan returns to patch stories
        audit.require(["map", "outcome", "read", "cut", "screens", "plan"], "file")  # passes once the plan is recorded

    def test_a_route_with_no_cut_pass_is_not_asked_for_one(self):
        audit.require(["map", "read"], "file", "docs")
        self.assertEqual(audit.route_steps("docs"), ("map", "read", "file", "report"))
        self.assertEqual(audit.route_steps("cut"), ("cut", "file", "report"))
        self.assertEqual(audit.route_steps("screens"), ("screens", "file", "report"))

    def test_missing_names_the_steps_left(self):
        audit.open_audit("s1")
        audit.mark("s1", "map")
        self.assertEqual(audit.missing("s1"), ["read", "file", "report"])

    def test_steps_line_lists_each_step_of_the_route_and_whether_it_ran(self):
        self.assertEqual(audit.steps_line(["map"]),
                         "steps: map ok, outcome pending, read pending, cut pending, screens pending, plan pending, file pending, report pending")
        self.assertEqual(audit.steps_line(["map"], "docs"), "steps: map ok, read pending, file pending, report pending")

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


class ReadCommand(unittest.TestCase):
    """audit.run with the model, the machine's load and the file ledger stood in for, so no git or claude runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.dict("os.environ", {"OLIVERCODE_HOME": self.tmp.name}))
        self.target = Path(self.tmp.name) / "repo"
        (self.target / "docs").mkdir(parents=True)
        (self.target / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r"}))
        self.marked, self.prompts, self.reply = [], [], {"code": 0, "cost_usd": 0.5, "structured": {"findings": [], "unread": []}}
        self.enterContext(mock.patch.object(audit.audit_ledger, "batches", lambda repo, size: [([f], 1) for f in ("a.py", "b.py") if f not in self.marked]))
        self.enterContext(mock.patch.object(audit.audit_ledger, "pending", lambda repo: [f for f in ("a.py", "b.py") if f not in self.marked]))
        self.enterContext(mock.patch.object(audit.audit_ledger, "mark", lambda repo, paths: self.marked.extend(paths)))
        self.enterContext(mock.patch.object(audit.load_guard, "advice", lambda load, cores: (1, True)))
        self.enterContext(mock.patch.object(audit.load_guard, "audit_reader_limit", lambda: 1))
        self.enterContext(mock.patch("lib.model.run_cli", lambda prompt, *a, **k: self.prompts.append(prompt) or self.reply))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def run_audit(self, session="s1", stop=lambda: ""):
        return audit.run(self.target, session, stop=stop)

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
        self.assertEqual([(0.5, True)], [(r["cost_usd"], r["audit"]) for r in rows])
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

    def test_an_open_audit_of_another_session_is_refused_with_that_sessions_name(self):
        findings.start(str(findings.ledger_path(self.target)), str(self.target), "chat-1", ["b1"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = audit.main(["audit.py", "run", str(self.target), "--session", "chat-2"])
        self.assertEqual((1, []), (code, self.prompts))
        self.assertIn("chat-1", out.getvalue())
