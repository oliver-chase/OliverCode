import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import audit


class AuditDriver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.dict("os.environ", {"OLIVERCODE_HOME": self.tmp.name}))

    def test_a_closed_or_unopened_session_has_nothing_due_or_missing(self):
        self.assertIsNone(audit.due("s1"))
        self.assertEqual(audit.missing("s1"), [])
        self.assertFalse(audit.is_open("s1"))

    def test_opening_starts_at_scope_and_is_idempotent(self):
        audit.open_audit("s1")
        self.assertEqual(audit.due("s1"), "scope")
        audit.mark("s1", "scope")
        audit.open_audit("s1")  # a second trigger does not reset progress
        self.assertEqual(audit.due("s1"), "measures")

    def test_each_step_runs_in_order_and_an_out_of_order_or_unknown_step_is_refused(self):
        audit.open_audit("s1")
        with self.assertRaises(audit.Refused):
            audit.mark("s1", "read")
        with self.assertRaises(audit.Refused):
            audit.mark("s1", "not-a-step")
        self.assertLess(audit.STEPS.index("file"), audit.STEPS.index("report"))
        for step in audit.STEPS:
            self.assertEqual(audit.due("s1"), step)
            audit.mark("s1", step)
        self.assertIsNone(audit.due("s1"))
        with self.assertRaises(audit.Refused):
            audit.mark("s1", "coverage")

    def test_require_refuses_the_first_missing_step_passes_once_it_ran_and_is_a_no_op_unopened(self):
        audit.require("never-opened", "coverage")  # does not raise
        audit.open_audit("s1")
        audit.mark("s1", "scope")
        with self.assertRaises(audit.Refused) as ctx:
            audit.require("s1", "report")
        self.assertIn("measures", str(ctx.exception))
        for step in ("measures", "read", "verify", "file", "report"):
            audit.mark("s1", step)
        audit.require("s1", "report")  # no longer refused

    def test_missing_names_the_steps_left_then_the_final_report_once_every_step_ran(self):
        audit.open_audit("s1")
        audit.mark("s1", "scope")
        self.assertEqual(audit.missing("s1")[0], "measures")
        for step in audit.STEPS[1:]:
            audit.mark("s1", step)
        self.assertIn("report: complete.", audit.missing("s1")[0])

    def test_steps_line_lists_each_step_and_whether_it_ran(self):
        audit.open_audit("s1")
        audit.mark("s1", "scope")
        line = audit.steps_line("s1")
        self.assertTrue(line.startswith("steps: scope ok, measures pending"))

    def test_close_stops_mark_and_leaves_the_audit_recorded_closed(self):
        audit.open_audit("s1")
        audit.close("s1")
        self.assertFalse(audit.is_open("s1"))
        with self.assertRaises(audit.Refused):
            audit.mark("s1", "scope")
        self.assertEqual(audit.missing("s1"), [])

    def test_cli_next_and_done(self):
        audit.open_audit("s1")
        self.assertEqual(audit.main(["audit.py", "s1", "next"]), 0)
        self.assertEqual(audit.main(["audit.py", "s1", "done", "--step", "read"]), 1)  # out of order
        self.assertEqual(audit.main(["audit.py", "s1", "done", "--step", "scope"]), 0)
        state = json.loads((Path(self.tmp.name) / "audits" / "sessions" / "s1.json").read_text())
        self.assertEqual(state["steps"], ["scope"])


if __name__ == "__main__":
    unittest.main()
