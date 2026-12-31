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
