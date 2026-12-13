"""Test the kanban baseline checker against saved field lists. No network and no gh.
Run: python3 -m unittest discover -p "test_*.py"   (from this folder)
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check_kanban_baseline as kb

HERE = Path(__file__).resolve().parent


def fixture(name):
    """board-correct, or that board with the QA lane removed."""
    fields = json.loads((HERE / "fixtures" / "board-correct.json").read_text(encoding="utf-8"))
    options = next(f for f in fields["fields"] if f["name"] == "Status")["options"]
    if name == "board-no-qa-lane":
        options[:] = [o for o in options if o["name"] != "QA"]
    return fields


def check(fields):
    return kb.check_baseline(fields, kb.load_baseline())


def _status(fields):
    return next(f for f in fields["fields"] if f["name"] == "Status")


def _narrow_priority_and_drop_size(fields):
    fields["fields"][:] = [f for f in fields["fields"] if f["name"] != "Size"]
    priority = next(f for f in fields["fields"] if f["name"] == "Priority")
    priority["options"] = priority["options"][:2]


class Baseline(unittest.TestCase):
    """Each row starts from one board and breaks one thing the baseline check must still catch, with its fix."""

    ROWS = {
        "a correct board has no differences": ("board-correct", None, []),
        "a missing lane is named with its fix": ("board-no-qa-lane", None, ["missing option QA", "Fix: add QA"]),
        "an extra lane is named extra": (
            "board-correct", lambda f: _status(f)["options"].append({"id": "x", "name": "Parked"}),
            ["extra option Parked"]),
        "a pull-request-driven lane is called out, not listed as merely extra": (
            "board-correct", lambda f: _status(f)["options"].append({"id": "x", "name": "PRs open"}),
            ["driven by pull requests"]),
        "a missing field and a narrowed option set are both reported": (
            "board-correct", _narrow_priority_and_drop_size,
            ["Size: the board has no single-select Size", "Priority: missing option P2"]),
        "a Status field of the wrong type is reported": (
            "board-correct", lambda f: _status(f).__setitem__("type", "ProjectV2Field"),
            ["no single-select Status"]),
    }

    def test_each_kind_of_difference_is_reported_with_its_fix(self):
        for name, (base, mutate, expect) in self.ROWS.items():
            with self.subTest(name):
                fields = fixture(base)
                if mutate:
                    mutate(fields)
                problems = check(fields)
                if not expect:
                    self.assertFalse(problems)
                for snippet in expect:
                    self.assertTrue(any(snippet in p for p in problems), f"{snippet!r} not in {problems}")

    def test_the_difference_count_in_the_printed_report_follows_the_board(self):
        lines = []
        ok = kb.run(fixture("board-correct"), out=lines.append)
        pr_board = fixture("board-correct")
        _status(pr_board)["options"].append({"id": "St5", "name": "In review"})
        bad = kb.run(pr_board, out=lines.append)
        self.assertEqual(0, ok)
        self.assertIn("matches", lines[0])
        self.assertEqual(1, bad)
        self.assertIn("1 difference", "\n".join(lines))


class BudgetAndFileMode(unittest.TestCase):
    def test_a_read_refused_for_graphql_points_stops_with_its_message_and_calls_no_gh(self):
        with mock.patch.object(kb.gh_budget, "points_refusal", return_value="GitHub has 10 GraphQL points left."), \
                mock.patch.object(kb.gh_budget.subprocess, "run") as run, self.assertRaises(SystemExit) as stop:
            kb.read_fields_from_gh({"projectNumber": 1, "projectOwner": "o"})
        self.assertIn("The baseline read did not run. GitHub has 10 GraphQL points left.", str(stop.exception))
        run.assert_not_called()

    def test_verify_baseline_mode_reads_a_file_and_never_calls_gh(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "backlog-config.json"
            config.write_text((HERE / "fixtures" / "backlog-config.json").read_text(encoding="utf-8"), encoding="utf-8")
            fields = Path(tmp) / "board-no-qa-lane.json"
            fields.write_text(json.dumps(fixture("board-no-qa-lane")), encoding="utf-8")
            stub = Path(tmp) / "gh"
            stub.write_text(f"#!/bin/sh\ntouch '{tmp}/gh-was-called'\nexit 1\n")
            stub.chmod(0o755)
            result = subprocess.run(
                [sys.executable, str(HERE / "check_board_hygiene.py"), "--config", str(config),
                 "--verify-baseline", "--fields-file", str(fields)],
                capture_output=True, text=True, env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"})
            self.assertFalse((Path(tmp) / "gh-was-called").exists())
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("missing option QA", result.stdout)
