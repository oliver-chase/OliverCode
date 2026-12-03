"""Tests for shared, batched Project writes; they use no network or gh binary."""
import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import batch_project as bp


CFG = {"repoOwner": "o", "repoName": "r", "projectId": "P", "fields": {
    "status": {"id": "FS", "options": {"Ready": "OS"}},
    "priority": {"id": "FP", "options": {"P1": "OP"}},
    "size": {"id": "FZ", "options": {"L": "OZ"}},
    "workType": {"id": "FW", "options": {"Story": "OW"}},
}}


class Runner:
    def __init__(self): self.calls = []
    def __call__(self, args):
        self.calls.append(args[-1])
        q = args[-1]
        if "projectItems" in q:
            data = {"repository": {f"i{i}": {"projectItems": {"nodes": []}} for i in range(q.count("projectItems"))}}
        elif "issue(number" in q:
            data = {"repository": {f"i{i}": {"id": f"C{i}"} for i in range(q.count(":issue("))}}
        elif "addProject" in q:
            # GitHub names the add payload field `item`, so the fake refuses the old name like the API does.
            data = {f"a{i}": {"item": {"id": f"I{i}"}} for i in range(q.count("addProject"))} if "{item{id}}" in q else {"errors": "projectV2Item"}
        else:
            data = {f"u{i}": {"projectV2Item": {"id": f"I{i}"}} for i in range(q.count("updateProject"))}
        return subprocess.CompletedProcess(args, 0, json.dumps({"data": data}), "")


class BatchProject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": self.tmp.name})
        self.env.start(); self.addCleanup(self.env.stop)
        self.cfg, self.input = Path(self.tmp.name) / "c.json", Path(self.tmp.name) / "i.json"
        self.cfg.write_text(json.dumps(CFG))

    def test_twelve_new_cards_use_one_add_and_four_update_mutations(self):
        self.input.write_text(json.dumps({"issues": [{"number": n, "fields": {"status": "Ready", "priority": "P1", "size": "L", "workType": "Story"}}
                                                     for n in range(1, 13)]}))
        runner, out = Runner(), io.StringIO()
        self.assertEqual(0, bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=runner, out=out))
        mutations = [call for call in runner.calls if "mutation" in call]
        self.assertEqual(1, sum("addProject" in call for call in mutations))
        self.assertEqual(4, sum("updateProject" in call for call in mutations))  # 48 updates, chunks of 15
        self.assertIn("48 field update(s)", out.getvalue())

    def test_a_hold_keeps_work_in_the_shared_queue_without_calling_gh(self):
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Ready"}}]}))
        bp.gh_budget.note_limit(seconds=60)
        runner, out = Runner(), io.StringIO()
        self.assertEqual(0, bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=runner, out=out))
        self.assertEqual([], runner.calls)
        self.assertIn("queued 1", out.getvalue())

    def test_a_job_that_can_never_succeed_leaves_the_queue(self):
        def failing(args):
            return subprocess.CompletedProcess(args, 1, "", "Could not resolve to an Issue")
        for number in (999999, 5):
            self.input.write_text(json.dumps({"issues": [{"number": number, "fields": {"status": "Ready"}}]}))
            err = io.StringIO()
            code = bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=failing if number == 999999 else Runner(), err=err, out=io.StringIO())
            self.assertEqual(1 if number == 999999 else 0, code)
        self.assertEqual([], json.loads((Path(self.tmp.name) / "gh-project-queue.json").read_text()))
        # A transient error keeps the job queued for the next run, and says so.
        def unavailable(args):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503: Service Unavailable")
        self.input.write_text(json.dumps({"issues": [{"number": 7, "fields": {"status": "Ready"}}]}))
        err = io.StringIO()
        bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=unavailable, err=err, out=io.StringIO())
        self.assertIn("kept #7", err.getvalue())
        queued = json.loads((Path(self.tmp.name) / "gh-project-queue.json").read_text())
        self.assertEqual([7], [i["number"] for job in queued for i in job["issues"]])

    def test_a_truncated_queue_is_kept_in_a_bad_copy(self):
        (Path(self.tmp.name) / "gh-project-queue.json").write_text('[{"cfg": {')
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Ready"}}]}))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=Runner(), out=io.StringIO())
        self.assertEqual('[{"cfg": {', (Path(self.tmp.name) / "gh-project-queue.json.bad").read_text())
        self.assertIn("kept as gh-project-queue.json.bad", stderr.getvalue())

    def test_a_hung_gh_call_times_out_and_the_change_stays_queued(self):
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Ready"}}]}))
        err = io.StringIO()
        with mock.patch.object(bp.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 120)) as run:
            bp.main(["--config", str(self.cfg), "--input", str(self.input)], err=err, out=io.StringIO())
        self.assertEqual(120, run.call_args.kwargs["timeout"])
        self.assertIn("kept #1 queued", err.getvalue())
        self.assertEqual([1], [i["number"] for job in self.queue() for i in job["issues"]])

    def test_one_bad_number_leaves_the_queue_and_the_good_work_queued_with_it_applies(self):
        bp.gh_budget.note_limit(seconds=60)
        self.input.write_text(json.dumps({"issues": [{"number": 5, "fields": {"status": "Ready"}}]}))
        bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=Runner(), out=io.StringIO())
        bp.gh_budget.clear()
        good = Runner()
        def runner(args):
            if "999999" in args[-1]:
                return subprocess.CompletedProcess(args, 1, "", "Could not resolve to an Issue")
            return good(args)
        self.input.write_text(json.dumps({"issues": [{"number": 999999, "fields": {"status": "Ready"}}]}))
        out, err = io.StringIO(), io.StringIO()
        code = bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=runner, out=out, err=err)
        self.assertEqual(1, code)
        self.assertIn("across 1 queued issue(s)", out.getvalue())
        self.assertIn("dropped #999999", err.getvalue())
        self.assertEqual([], json.loads((Path(self.tmp.name) / "gh-project-queue.json").read_text()))

    def test_an_area_field_is_refused_in_one_line_and_nothing_is_queued(self):
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"area": "fleet-wide"}}]}))
        err = io.StringIO()
        self.assertEqual(2, bp.main(["--config", str(self.cfg), "--input", str(self.input)], err=err, out=io.StringIO()))
        self.assertEqual(1, len(err.getvalue().strip().splitlines()))
        self.assertIn("area='fleet-wide' is not in the config", err.getvalue())
        self.assertFalse((Path(self.tmp.name) / "gh-project-queue.json").exists())

    def test_unknown_config_value_refuses_before_queueing(self):
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Nope"}}]}))
        self.assertEqual(2, bp.main(["--config", str(self.cfg), "--input", str(self.input)], err=io.StringIO()))

    def queue(self):
        return json.loads((Path(self.tmp.name) / "gh-project-queue.json").read_text())

    def test_the_replay_waits_for_a_hold_then_sends_the_queued_writes(self):
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Ready"}}]}))
        bp.gh_budget.note_limit(seconds=60)
        bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=Runner(), out=io.StringIO())
        held = Runner()
        self.assertEqual(0, bp.replay(runner=held, out=io.StringIO(), err=io.StringIO()))
        self.assertEqual([], held.calls)
        self.assertEqual(1, len(self.queue()))
        bp.gh_budget.clear()
        out = io.StringIO()
        self.assertEqual(0, bp.replay(runner=held, out=out, err=io.StringIO()))
        self.assertIn("applied 1 field update(s) across 1 queued issue(s)", out.getvalue())
        self.assertEqual([], self.queue())

    def test_the_write_cap_keeps_queued_work_without_a_write(self):
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Ready"}}]}))
        runner = Runner()
        with mock.patch.object(bp.gh_budget, "WRITES_PER_HOUR", 1):
            bp.gh_budget.reserve_write()
            self.assertEqual(1, bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=runner, out=io.StringIO(), err=io.StringIO()))
        self.assertFalse([call for call in runner.calls if "addProject" in call or "updateProject" in call])
        self.assertEqual(1, len(self.queue()))

    def test_an_archived_card_leaves_the_queue_on_one_line_and_is_not_sent_again(self):
        archived = "The item is archived and cannot be updated"
        fake, updates = Runner(), []
        def runner(args):
            if "updateProject" in args[-1]:
                updates.append(args[-1])
                return subprocess.CompletedProcess(args, 1, "", archived)
            return fake(args)
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Ready"}}]}))
        err = io.StringIO()
        self.assertEqual(1, bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=runner, err=err, out=io.StringIO()))
        dropped = [line for line in err.getvalue().splitlines() if "dropped" in line]
        self.assertEqual(1, len(dropped))
        self.assertIn("dropped #1: The item is archived and cannot be updated", dropped[0])
        self.assertEqual([], self.queue())
        updates.clear()
        self.assertEqual(0, bp.replay(runner=runner, out=io.StringIO(), err=io.StringIO()))
        self.assertEqual([], updates)

    def cards(self, archived=(), refuse=None):
        """A fake gh whose every issue already has a card, the numbers in archived have archived cards, and
        refuse(call_index, query) may return a failed CompletedProcess for a write. It records every query it gets."""
        fake, self.calls = Runner(), []
        def runner(args):
            query = args[-1]
            self.calls.append(query)
            if "projectItems" in query:
                data = {"repository": {}}
                for alias, number in re.findall(r"(i\d+):issue\(number:(\d+)\)", query):
                    node = {"id": f"I{number}", "isArchived": int(number) in archived, "project": {"id": "P"}}
                    data["repository"][alias] = {"projectItems": {"nodes": [node]}}
                return subprocess.CompletedProcess(args, 0, json.dumps({"data": data}), "")
            if "updateProject" in query and refuse:
                failure = refuse(len([q for q in self.calls if "updateProject" in q]) - 1, query)
                if failure:
                    return failure
            return fake(args)
        return runner

    def writes(self):
        """The update mutations the fake saw, as (number of field updates, query text) pairs."""
        return [(q.count("updateProjectV2ItemFieldValue("), q) for q in self.calls if "updateProject" in q]

    def test_an_archived_card_is_left_out_before_any_write_and_the_rest_go_in_chunks_of_fifteen(self):
        numbers = list(range(1, 21))
        self.input.write_text(json.dumps({"issues": [{"number": n, "fields": {"status": "Ready"}} for n in numbers]}))
        err, out = io.StringIO(), io.StringIO()
        code = bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=self.cards(archived={2}), err=err, out=out)
        self.assertEqual(1, code)
        self.assertNotIn("grouped send failed", err.getvalue())
        dropped = [line for line in err.getvalue().splitlines() if "dropped" in line]
        self.assertEqual(1, len(dropped))
        self.assertIn("dropped #2: its card is archived, so it cannot be changed", dropped[0])
        writes = self.writes()
        self.assertEqual([15, 4], [count for count, _ in writes])
        self.assertFalse(any('itemId:"I2"' in query for _, query in writes))
        self.assertEqual([], self.queue())

    def test_the_grouped_error_is_printed_before_the_fallback(self):
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Ready"}}, {"number": 2, "fields": {"status": "Ready"}}]}))
        refuse = lambda index, query: subprocess.CompletedProcess([], 1, "", "Field value is invalid")
        err = io.StringIO()
        bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=self.cards(refuse=refuse), err=err, out=io.StringIO())
        lines = err.getvalue().splitlines()
        self.assertIn("grouped send failed: Field value is invalid", lines[0])
        self.assertIn("kept #1", lines[1])
        self.assertEqual(2, len(self.queue()[0]["issues"]))

    def test_an_update_GitHub_accepted_is_not_sent_again_by_the_fallback(self):
        numbers = range(1, 9)  # 8 issues x 4 fields = 32 updates, so the grouped send makes chunks of 15, 15 and 2
        fields = {"status": "Ready", "priority": "P1", "size": "L", "workType": "Story"}
        self.input.write_text(json.dumps({"issues": [{"number": n, "fields": fields} for n in numbers]}))
        refuse_second = lambda index, query: subprocess.CompletedProcess([], 1, "", "Field value is invalid") if index == 1 else None
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(0, bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=self.cards(refuse=refuse_second), out=out, err=err))
        writes = self.writes()
        # Grouped: the first chunk (15 updates) was accepted, the second was refused. The fallback sends only the other 17.
        self.assertEqual([15, 15], [count for count, _ in writes[:2]])
        fallback = writes[2:]
        self.assertEqual(17, sum(count for count, _ in fallback))
        self.assertFalse(any(f'itemId:"I{n}"' in query for n in (1, 2, 3) for _, query in fallback))
        self.assertIn("applied 32 field update(s) across 8 queued issue(s)", out.getvalue())
        self.assertEqual([], self.queue())

    def test_a_limit_after_a_dropped_issue_still_prints_the_drop_and_keeps_the_rest_queued(self):
        self.input.write_text(json.dumps({"issues": [{"number": 1, "fields": {"status": "Ready"}}, {"number": 2, "fields": {"status": "Ready"}}]}))
        def refuse(index, query):
            if index == 0:
                return subprocess.CompletedProcess([], 1, "", "Field value is invalid")
            if 'itemId:"I1"' in query:
                return subprocess.CompletedProcess([], 1, "", "Could not resolve to an Issue")
            return subprocess.CompletedProcess([], 1, "", "API rate limit exceeded")
        err, out = io.StringIO(), io.StringIO()
        code = bp.main(["--config", str(self.cfg), "--input", str(self.input)], runner=self.cards(refuse=refuse), err=err, out=out)
        self.assertEqual(1, code)
        self.assertIn("dropped #1: Could not resolve to an Issue", err.getvalue())
        self.assertIn("rate-limited work stays queued", err.getvalue())
        queued = self.queue()
        self.assertEqual([2], [i["number"] for job in queued for i in job["issues"]])

