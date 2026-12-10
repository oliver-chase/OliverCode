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
    "priority": {"id": "FP", "options": {"P0": "OP0", "P1": "OP"}},
    "size": {"id": "FZ", "options": {"L": "OZ"}},
    "workType": {"id": "FW", "options": {"Story": "OW"}},
}}


def ready(*numbers):
    return [{"number": n, "fields": {"status": "Ready"}} for n in numbers]


class Runner:
    """A fake gh: archived (a set of numbers) gives every issue a card, refuse(index, query) may
    fail an update, and bodies maps an issue number to its body."""
    def __init__(self, archived=None, refuse=None, bodies=None):
        self.calls, self.archived, self.refuse, self.bodies = [], archived, refuse, bodies or {}
    def __call__(self, args):
        q = args[-1]
        self.calls.append(q)
        if "updateProject" in q and self.refuse:
            failure = self.refuse(len(self.writes()) - 1, q)
            if failure: return failure
        if "projectItems" in q:
            data = {"repository": {}}
            for alias, number in re.findall(r"(i\d+):issue\(number:(\d+)\)", q):
                node = {"id": f"I{number}", "isArchived": int(number) in (self.archived or ()), "project": {"id": "P"}}
                cards = [] if self.archived is None else [node]
                body = self.bodies.get(int(number), "")
                data["repository"][alias] = {"id": f"C{number}", "body": body,
                                             "projectItems": {"nodes": cards}}
            return subprocess.CompletedProcess(args, 0, json.dumps({"data": data}), "")
        elif "addProject" in q:
            # GitHub names the add payload field `item`, so the fake refuses the old name like the API does.
            data = {f"a{i}": {"item": {"id": f"I{i}"}} for i in range(q.count("addProject"))} if "{item{id}}" in q else {"errors": "projectV2Item"}
        else:
            data = {f"u{i}": {"projectV2Item": {"id": f"I{i}"}} for i in range(q.count("updateProject"))}
        return subprocess.CompletedProcess(args, 0, json.dumps({"data": data}), "")

    def writes(self):
        return [(q.count("updateProjectV2ItemFieldValue("), q) for q in self.calls if "updateProject" in q]


class BatchProject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": self.tmp.name})
        self.env.start(); self.addCleanup(self.env.stop)
        self.cfg, self.input = Path(self.tmp.name) / "c.json", Path(self.tmp.name) / "i.json"
        self.cfg.write_text(json.dumps(CFG))

    def send(self, issues, **kw):
        self.input.write_text(json.dumps({"issues": issues}))
        return bp.main(["--config", str(self.cfg), "--input", str(self.input)], **kw)

    def test_twelve_new_cards_use_one_read_one_add_and_four_update_mutations(self):
        runner, out = Runner(), io.StringIO()
        self.assertEqual(0, self.send([{"number": n, "fields": {"status": "Ready", "priority": "P1", "size": "L", "workType": "Story"}}
                                       for n in range(1, 13)], runner=runner, out=out))
        reads = [call for call in runner.calls if "mutation" not in call]
        self.assertEqual(1, len(reads))  # the discovery read also returns each issue's node ID
        mutations = [call for call in runner.calls if "mutation" in call]
        adds = [call for call in mutations if "addProject" in call]
        self.assertEqual(1, len(adds))
        self.assertIn('contentId:"C12"', adds[0])
        self.assertEqual(4, sum("updateProject" in call for call in mutations))  # 48 updates, chunks of 15
        self.assertIn("48 field update(s)", out.getvalue())

    def test_a_blank_field_takes_its_value_from_the_body_and_the_input_still_wins(self):
        runner, out = Runner(bodies={1: "Priority: P1. Size: L. Work type: Story."}), io.StringIO()
        issue = {"number": 1, "fields": {"status": "Ready", "priority": "P1"}}
        self.assertEqual(0, self.send([issue], runner=runner, out=out))
        queries = [query for _, query in runner.writes()]
        self.assertEqual(1, len(queries))
        self.assertIn('fieldId:"FZ"', queries[0])  # Size from the body
        self.assertIn('fieldId:"FW"', queries[0])  # Work type from the body
        self.assertIn("applied 4 field update(s)", out.getvalue())

    def test_an_input_value_that_differs_from_the_body_is_printed_and_sent(self):
        runner, err = Runner(bodies={1: "Priority: P2. Size: L. Work type: Story."}), io.StringIO()
        issue = {"number": 1, "fields": {"priority": "P0"}}
        self.assertEqual(0, self.send([issue], runner=runner, err=err, out=io.StringIO()))
        self.assertIn('singleSelectOptionId:"OP0"', runner.writes()[0][1])
        self.assertIn("Priority is set to P0, but the body still says P2", err.getvalue())

    def test_a_hold_keeps_work_in_the_shared_queue_without_calling_gh(self):
        bp.gh_budget.note_limit(seconds=60)
        runner, out = Runner(), io.StringIO()
        self.assertEqual(0, self.send(ready(1), runner=runner, out=out))
        self.assertEqual([], runner.calls)
        self.assertIn("queued 1", out.getvalue())

    def test_a_truncated_queue_is_kept_in_a_bad_copy(self):
        (Path(self.tmp.name) / "gh-project-queue.json").write_text('[{"cfg": {')
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.send(ready(1), runner=Runner(), out=io.StringIO())
        self.assertEqual('[{"cfg": {', (Path(self.tmp.name) / "gh-project-queue.json.bad").read_text())
        self.assertIn("kept as gh-project-queue.json.bad", stderr.getvalue())

    def test_a_hung_gh_call_times_out_and_the_change_stays_queued(self):
        err = io.StringIO()
        with mock.patch.object(bp.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 120)) as run:
            self.send(ready(1), err=err, out=io.StringIO())
        self.assertEqual(120, run.call_args.kwargs["timeout"])
        self.assertIn("kept #1 queued", err.getvalue())
        self.assertEqual([1], [i["number"] for job in self.queue() for i in job["issues"]])

    def test_one_bad_number_leaves_the_queue_and_the_good_work_queued_with_it_applies(self):
        bp.gh_budget.note_limit(seconds=60)
        self.send(ready(5), runner=Runner(), out=io.StringIO())
        bp.gh_budget.clear()
        good = Runner()
        def runner(args):
            if "999999" in args[-1]:
                return subprocess.CompletedProcess(args, 1, "", "Could not resolve to an Issue")
            return good(args)
        out, err = io.StringIO(), io.StringIO()
        code = self.send(ready(999999), runner=runner, out=out, err=err)
        self.assertEqual(1, code)
        self.assertIn("across 1 queued issue(s)", out.getvalue())
        self.assertIn("dropped #999999", err.getvalue())
        self.assertEqual([], json.loads((Path(self.tmp.name) / "gh-project-queue.json").read_text()))

    def test_unknown_config_value_refuses_before_queueing(self):
        self.assertEqual(2, self.send([{"number": 1, "fields": {"status": "Nope"}}], err=io.StringIO()))

    def queue(self):
        return json.loads((Path(self.tmp.name) / "gh-project-queue.json").read_text())

    def test_the_replay_waits_for_a_hold_then_sends_the_queued_writes(self):
        bp.gh_budget.note_limit(seconds=60)
        self.send(ready(1), runner=Runner(), out=io.StringIO())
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
        runner = Runner()
        with mock.patch.object(bp.gh_budget, "WRITES_PER_HOUR", 1):
            bp.gh_budget.reserve_write()
            self.assertEqual(1, self.send(ready(1), runner=runner, out=io.StringIO(), err=io.StringIO()))
        self.assertFalse([call for call in runner.calls if "addProject" in call or "updateProject" in call])
        self.assertEqual(1, len(self.queue()))

    def test_an_archived_card_leaves_the_queue_on_one_line_and_is_not_sent_again(self):
        archived = "The item is archived and cannot be updated"
        runner = Runner(archived=(), refuse=lambda i, q: subprocess.CompletedProcess(None, 1, "", archived))
        err = io.StringIO()
        self.assertEqual(1, self.send(ready(1), runner=runner, err=err, out=io.StringIO()))
        dropped = [line for line in err.getvalue().splitlines() if "dropped" in line]
        self.assertEqual(1, len(dropped))
        self.assertIn("dropped #1: The item is archived and cannot be updated", dropped[0])
        self.assertEqual([], self.queue())
        runner.calls.clear()
        self.assertEqual(0, bp.replay(runner=runner, out=io.StringIO(), err=io.StringIO()))
        self.assertEqual([], runner.writes())

    def test_an_archived_card_is_left_out_before_any_write_and_the_rest_go_in_chunks_of_fifteen(self):
        err, out = io.StringIO(), io.StringIO()
        runner = Runner(archived={2})
        code = self.send(ready(*range(1, 21)), runner=runner, err=err, out=out)
        self.assertEqual(1, code)
        self.assertNotIn("grouped send failed", err.getvalue())
        dropped = [line for line in err.getvalue().splitlines() if "dropped" in line]
        self.assertEqual(1, len(dropped))
        self.assertIn("dropped #2: its card is archived, so it cannot be changed", dropped[0])
        writes = runner.writes()
        self.assertEqual([15, 4], [count for count, _ in writes])
        self.assertFalse(any('itemId:"I2"' in query for _, query in writes))
        self.assertEqual([], self.queue())

    def test_the_grouped_error_is_printed_before_the_fallback(self):
        refuse = lambda index, query: subprocess.CompletedProcess([], 1, "", "Field value is invalid")
        err = io.StringIO()
        runner = Runner(archived=(), refuse=refuse)
        self.send(ready(1, 2), runner=runner, err=err, out=io.StringIO())
        lines = err.getvalue().splitlines()
        self.assertIn("grouped send failed: Field value is invalid", lines[0])
        self.assertIn("kept #1", lines[1])
        self.assertEqual(2, len(self.queue()[0]["issues"]))

    def test_an_update_GitHub_accepted_is_not_sent_again_by_the_fallback(self):
        # 8 issues x 4 fields = 32 updates, so the grouped send makes chunks of 15, 15 and 2
        fields = {"status": "Ready", "priority": "P1", "size": "L", "workType": "Story"}
        refuse_second = lambda index, query: subprocess.CompletedProcess([], 1, "", "Field value is invalid") if index == 1 else None
        out, err = io.StringIO(), io.StringIO()
        runner = Runner(archived=(), refuse=refuse_second)
        self.assertEqual(0, self.send([{"number": n, "fields": fields} for n in range(1, 9)], runner=runner, out=out, err=err))
        writes = runner.writes()
        # Grouped: the first chunk (15 updates) was accepted, the second was refused. The fallback sends only the other 17.
        self.assertEqual([15, 15], [count for count, _ in writes[:2]])
        fallback = writes[2:]
        self.assertEqual(17, sum(count for count, _ in fallback))
        self.assertFalse(any(f'itemId:"I{n}"' in query for n in (1, 2, 3) for _, query in fallback))
        self.assertIn("applied 32 field update(s) across 8 queued issue(s)", out.getvalue())
        self.assertEqual([], self.queue())

    def test_two_queued_jobs_for_one_issue_send_as_one_update_mutation_with_both_fields(self):
        bp.gh_budget.note_limit(seconds=60)
        self.send([{"number": 1, "fields": {"status": "Ready"}}], runner=Runner(), out=io.StringIO())
        bp.gh_budget.clear()
        runner, out = Runner(), io.StringIO()
        self.assertEqual(0, self.send([{"number": 1, "fields": {"priority": "P1"}}], runner=runner, out=out))
        writes = runner.writes()
        self.assertEqual(1, len(writes))
        self.assertIn('fieldId:"FS"', writes[0][1])
        self.assertIn('fieldId:"FP"', writes[0][1])
        self.assertIn("applied 2 field update(s) across 1 queued issue(s)", out.getvalue())

    def test_a_502_once_is_retried_as_the_same_grouped_write_without_the_per_issue_fallback(self):
        failed = [True]
        def refuse_once(index, query):
            if failed[0]:
                failed[0] = False
                return subprocess.CompletedProcess([], 1, "", "HTTP 502: Bad Gateway")
        err, out = io.StringIO(), io.StringIO()
        runner = Runner(archived=(), refuse=refuse_once)
        self.assertEqual(0, self.send(ready(1, 2), runner=runner, err=err, out=out))
        queries = [query for _, query in runner.writes()]
        self.assertEqual(2, len(queries))  # the 502 and its one retry
        self.assertEqual(queries[0], queries[1])
        self.assertNotIn("grouped send failed", err.getvalue())
        self.assertIn("applied 2 field update(s) across 2 queued issue(s)", out.getvalue())

    def test_a_limit_after_a_dropped_issue_still_prints_the_drop_and_keeps_the_rest_queued(self):
        def refuse(index, query):
            if index == 0:
                return subprocess.CompletedProcess([], 1, "", "Field value is invalid")
            if 'itemId:"I1"' in query:
                return subprocess.CompletedProcess([], 1, "", "Could not resolve to an Issue")
            return subprocess.CompletedProcess([], 1, "", "API rate limit exceeded")
        err, out = io.StringIO(), io.StringIO()
        runner = Runner(archived=(), refuse=refuse)
        code = self.send(ready(1, 2), runner=runner, err=err, out=out)
        self.assertEqual(1, code)
        self.assertIn("dropped #1: Could not resolve to an Issue", err.getvalue())
        self.assertIn("rate-limited work stays queued", err.getvalue())
        queued = self.queue()
        self.assertEqual([2], [i["number"] for job in queued for i in job["issues"]])


class TestQueuedFieldIds(unittest.TestCase):  # #1755
    """A queued update whose field ID the Project no longer has is named once and dropped; the other entries still apply."""
    CFG = {"repoOwner": "acme", "repoName": "app", "projectId": "P1",
           "fields": {"status": {"id": "GOOD", "options": {"Ready": "o1"}}, "lane": {"id": "DEAD", "options": {"Ready": "o2"}}}}

    def send(self, queued):
        bp.with_queue(lambda queue: (None, [{"cfg": self.CFG, "issues": issues} for issues in queued]))
        applied = []

        def runner(args):
            query = args[-1].split("query=", 1)[1]
            if "projectItems" in query:
                count = len(re.findall(r"i\d+:issue", query))
                nodes = {f"i{n}": {"id": f"C{n}", "body": "", "projectItems": {"nodes": [
                    {"id": f"item{n}", "isArchived": False, "project": {"id": "P1"}}]}}
                         for n in range(count)}
                return subprocess.CompletedProcess(args, 0, json.dumps({"data": {"repository": nodes}}), "")
            if 'fieldId:"DEAD"' in query:
                return subprocess.CompletedProcess(args, 1, "", "GraphQL: Could not resolve to a node with the global id of 'DEAD'")
            applied.append(query)
            return subprocess.CompletedProcess(args, 0, json.dumps({"data": {}}), "")

        err, out = io.StringIO(), io.StringIO()
        # The write cap is shared by every test in this process, so the send is not held by earlier tests' writes.
        with mock.patch.object(bp.gh_budget, "refusal", return_value=""), \
                mock.patch.object(bp.gh_budget, "reserve_write", return_value=""):
            code = bp.report(bp.send(self.CFG, runner, err), out, err)
        queue = bp.with_queue(lambda queue: (queue, queue))
        return code, err.getvalue(), out.getvalue(), applied, queue

    def test_a_dead_field_is_named_once_dropped_and_the_other_entries_still_apply(self):
        code, err, out, applied, queue = self.send([
            [{"number": 1405, "fields": {"lane": "Ready"}}],
            [{"number": 1421, "fields": {"lane": "Ready"}}],
            [{"number": 1500, "fields": {"status": "Ready"}}],
        ])
        self.assertEqual(1, code)
        self.assertEqual(1, err.count("dropped #1405"))
        self.assertEqual(1, err.count("dropped #1421"))
        self.assertIn("applied 1 field update(s) across 1 queued issue(s)", out)
        self.assertEqual(1, sum('fieldId:"GOOD"' in query for query in applied))
        self.assertEqual([], queue)

    def test_a_clean_queue_applies_every_entry_and_empties(self):
        code, err, out, applied, queue = self.send([
            [{"number": 1500, "fields": {"status": "Ready"}}],
            [{"number": 1501, "fields": {"status": "Ready"}}],
        ])
        self.assertEqual(0, code)
        self.assertEqual("", err)
        self.assertIn("applied 2 field update(s) across 2 queued issue(s)", out)
        self.assertEqual([], queue)
