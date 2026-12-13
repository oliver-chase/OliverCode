import tempfile
import unittest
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

    def test_opening_starts_at_map_and_is_idempotent(self):
        audit.open_audit("s1")
        self.assertEqual(audit.due("s1"), "map")
        audit.mark("s1", "map")
        audit.open_audit("s1")  # a second trigger does not reset progress
        self.assertEqual(audit.due("s1"), "read")

    def test_each_step_runs_in_order_and_an_out_of_order_or_unknown_step_is_refused(self):
        audit.open_audit("s1")
        self.assertEqual(audit.STEPS, ("map", "read", "file", "report"))
        for bad in ("file", "not-a-step"):
            with self.assertRaises(audit.Refused):
                audit.mark("s1", bad)
        for step in audit.STEPS:
            self.assertEqual(audit.due("s1"), step)
            audit.mark("s1", step)
        self.assertIsNone(audit.due("s1"))
        with self.assertRaises(audit.Refused):
            audit.mark("s1", "map")

    def test_require_refuses_the_first_missing_step_passes_once_it_ran_and_is_a_no_op_unopened(self):
        audit.require("never-opened", "report")  # does not raise
        audit.open_audit("s1")
        audit.mark("s1", "map")
        with self.assertRaises(audit.Refused) as ctx:
            audit.require("s1", "file")
        self.assertIn("read", str(ctx.exception))
        audit.mark("s1", "read")
        audit.mark("s1", "file")
        audit.require("s1", "file")  # no longer refused

    def test_missing_names_the_steps_left(self):
        audit.open_audit("s1")
        audit.mark("s1", "map")
        self.assertEqual(audit.missing("s1"), ["read", "file", "report"])

    def test_steps_line_lists_each_step_and_whether_it_ran(self):
        audit.open_audit("s1")
        audit.mark("s1", "map")
        self.assertEqual(audit.steps_line("s1"), "steps: map ok, read pending, file pending, report pending")

    def test_close_stops_mark_and_leaves_the_audit_recorded_closed(self):
        audit.open_audit("s1")
        audit.close("s1")
        self.assertFalse(audit.is_open("s1"))
        with self.assertRaises(audit.Refused):
            audit.mark("s1", "map")
        self.assertEqual(audit.missing("s1"), [])


if __name__ == "__main__":
    unittest.main()
