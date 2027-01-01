"""drain_story: one story's work and the usage limit. Every effect is injected."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from _drain_case import END_AT, DrainStubs, FakeIo, Patched, issue, state
from lib import cmd_found, cmd_headsdown, owner_queue, drain_io, drain_story, standard, story_state


class UsageLimitStop(DrainStubs):
    """#1677: a crash after another session met the usage limit restarts nothing and counts no failure."""

    def test_a_crash_after_another_session_met_the_limit_restarts_nothing_and_counts_no_failure(self):
        io, st = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "claude exited 1"}]}), {**state(), "stops": {9: story_state.Stop("usage-limit", "limit")}}
        io.save_work = lambda wt, n: self.fail("the story did not stop for itself")
        self.assertEqual((False, 10), drain_story.work_story(io, issue(1), st, mock.Mock()))
        self.assertEqual(([1], [1], [9]), (io.started, io.kept, list(st["stops"])))
        self.assertIn("usage limit reached in another session, so the builder was not restarted", io.comments[0][1])

class DrainCase(Patched):
    def test_reader_reports_longer_than_a_brief_reach_the_builder_whole_through_one_saved_file_and_a_retry_gives_the_same(self):
        audit = issue(1, "Read with the audit skill.", title="Audit the repo")
        reports = [f"file{i}.py: finding {i} " + "x" * 2000 for i in range(6)]
        io = FakeIo([audit], builds={1: [{"done": True, "summary": "Run output: ok"}]})
        io.repo, io.read_waves, notes = Path("/r/repo"), lambda wt, keep: (reports, []), []
        io.build = lambda i, wt, note: notes.append(note) or {"done": True, "summary": "Run output: ok"}
        st = state()
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home}):
            drain_story.work_story(io, audit, st, mock.Mock())
            saved = Path(home) / "audits" / "repo" / "runs" / "story-1-reports.md"
            self.assertEqual("\n\n".join(reports), saved.read_text())
            self.assertIn(f"6 reader reports", notes[0])
            self.assertIn(str(saved), notes[0])
            self.assertIn(str(saved), io.comments[0][1])
            self.assertNotIn("finding 5", notes[0])
            io.read_waves, io.on_main = lambda wt, keep: ([], []), set()  # a retry reads nothing and keeps the first brief
            drain_story.work_story(io, audit, st, mock.Mock())
            self.assertEqual(notes[0], notes[1])
            key = "sk-" + "a1B2c3D4" * 5  # a finding that quotes a key is kept as its file and the reports, with no part of the key
            drain_story.keep_findings(f"Found: a.py:3 holds {key} in code\nFound: b.py:4 plain bug\nUnread: none", "o/r", 5, saved)
            rows = (Path(home) / "found.jsonl").read_text()
            self.assertNotIn(key[:10], rows)
            self.assertIn("in a.py quotes a secret", rows)
            self.assertIn("story-1-reports.md", rows)
            self.assertIn("b.py:4 plain bug", rows)

    def test_a_checkout_edited_after_the_start_lands_nothing_and_the_run_builds_on(self):  # #2094
        io = FakeIo([issue(1)])
        io.blocker = "the installed checkout is edited (a.py) and cannot take a landing"
        closed, why = drain_story.land_and_close(io, Path("/wt/1"), 1)
        self.assertEqual((False, io.blocker, []), (closed, why, io.closed))

    def test_a_close_refused_for_a_checkout_that_lacks_the_commit_is_retried_once_after_an_update(self):  # #2026
        io = FakeIo([issue(1)])
        refusals = iter(["the installed checkout at /oc lacks abc even after `olivercode update`", ""])
        close = io.close_by_script
        io.close_by_script = lambda wt, n, why, stage="landed": (False, r) if (r := next(refusals)) else close(wt, n, why, stage)
        drain_story.finish(io, Path("/wt/1"), 1, "pushed")
        self.assertEqual(([1], 1), (io.closed, io.updated))

    def test_new_commits_land_before_the_landed_shortcut_and_no_commit_takes_it_only_when_main_holds_the_story(self):
        io = FakeIo([issue(1)])
        io.already = True
        landed = []
        io.land = lambda wt, n: landed.append(n) or (True, "RESULT pushed")
        self.assertEqual((True, "RESULT pushed"), drain_story.land_and_close(io, Path("/wt/1"), 1))
        self.assertEqual([1], landed)
        io.commits = lambda wt: 0
        self.assertEqual((True, "already on the default branch"), drain_story.land_and_close(io, Path("/wt/1"), 1))
        self.assertEqual([1], landed)
        io.already = False
        self.assertFalse(drain_story.land_and_close(io, Path("/wt/1"), 1)[0])


    def test_a_builder_out_of_turns_twice_with_no_commit_stops_for_a_split_but_one_that_then_commits_goes_on(self):
        turns = {"done": False, "reason": "claude exited 1, stop reason max_turns", "max_turns": True}
        io = FakeIo([issue(1)], builds={1: [dict(turns), dict(turns)]})
        io.commit_count = 0
        self.assertEqual((False, 20), drain_story.work_story(io, issue(1), state(), mock.Mock()))
        self.assertEqual(([1, 1], [1]), (io.started, io.kept))
        self.assertIn("needs a split", io.comments[0][1])
        io = FakeIo([issue(2)], builds={2: [dict(turns)]})
        queued = mock.Mock()
        self.assertEqual((None, 20), drain_story.work_story(io, issue(2), state(), queued))
        queued.assert_called_once()

    def test_a_blocked_line_lands_the_commit_only_when_it_is_checked_and_the_build_was_not_stuck_capped_or_out_of_turns(self):
        blocked = {"done": False, "reason": "stopped", "summary": "Blocked: one file"}
        for extra, passes, queues in (({}, True, 1), ({}, False, 0), ({"stuck": True}, True, 0), ({"capped": True}, True, 0), ({"timed_out": True}, True, 0), ({"max_turns": True}, True, 0)):
            io = FakeIo([issue(1)], builds={1: [{**blocked, **extra}, {**blocked, **extra}]})
            io.passes = passes
            queued = mock.Mock()
            drain_story.work_story(io, issue(1), state(), queued)
            self.assertEqual(queues, queued.call_count, (extra, passes))
            self.assertEqual([1] * queues, getattr(io, "remainders", []))
        done = {"done": True, "reason": "ok"}  # a finished build is read first after a Not done line or an unproven stop (#3518)
        for name, summary, earlier, passes, queues in (("not done", "Not done: scenario 2", False, True, 1), ("not done, unproven", "Not done: scenario 2", False, False, 0),
                                                       ("unproven stop", "Run output: ok", True, False, 0), ("unproven stop, proven", "Run output: ok", True, True, 1),
                                                       ("no earlier stop", "Run output: ok", False, False, 1), ("comments unread", "Run output: ok", False, False, 0),
                                                       ("none left", "Not done: none. Every scenario is met.", False, False, 1)):
            io = FakeIo([issue(1)], builds={1: [{**done, "summary": summary}] * 2})
            io.passes = passes
            io.unread = "HTTP 502" if name == "comments unread" else ""  # comments that could not be read start the reader (#3556)
            if earlier:
                io.comment(1, f"{drain_story.IDLE} {drain_story.NOT_PASSED} report as proof")
            queued = mock.Mock()
            drain_story.work_story(io, issue(1), state(), queued)
            self.assertEqual(queues, queued.call_count, name)
            if not queues:
                self.assertIn("scenario 2 is unproven", io.comments[-1][1])
        for name, reads, builds, queues in (("finding then pass", ["fold the test", ""], 2, 1), ("two findings", ["fold the test", "still unfolded"], 2, 0)):  # one more builder round after a finding
            io = FakeIo([issue(1)], builds={1: [{**done, "summary": "Not done: scenario 2"}] * 2})
            io.unmet = lambda i, wt, lines=(), reads=reads: reads.pop(0)
            queued = mock.Mock()
            drain_story.work_story(io, issue(1), state(), queued)
            self.assertEqual((builds, queues), (len(io.started), queued.call_count), name)
            if not queues:
                self.assertIn("still unfolded", io.comments[-1][1])



class FoundLines(unittest.TestCase):
    """A lost finding is never seen again, so each report case is proved."""

    def test_each_found_line_of_a_report_is_saved_once_with_its_repo_and_story(self):
        cases = (("Found: the export drops the last row", ["the export drops the last row"]),
                 ("Not done: x\nFound: a\n- Found: b", ["a", "b"]),
                 ("Found: none", []), ("all done", []), ("Found: a\nFound: a", ["a"]),
                 ("**Found:**\n- the list drops\n  a row\n\n- `x` fails\n\nDone.\n- not a finding", ["the list drops a row", "`x` fails"]),
                 ("**Found:** a", ["a"]), ("**Found:**\n- none", []))
        for report, want in cases:
            with self.subTest(report=report), tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home}):
                with mock.patch.object(cmd_found.failure_log, "home", return_value=Path(home)):
                    drain_story.save_found(report, "o/r", 7)
                    drain_story.save_found(report, "o/r", 7)  # the same report read twice
                    rows = cmd_found.open_items()
                self.assertEqual(want, [r["text"] for r in rows])
                self.assertTrue(all((r["repo"], r["story"]) == ("o/r", 7) for r in rows))

    def test_a_list_that_cannot_be_written_goes_to_the_failure_log_and_the_story_goes_on(self):
        with mock.patch.object(owner_queue, "save_found", side_effect=OSError("denied")), mock.patch.object(drain_story.failure_log, "record") as record:
            drain_story.save_found("Found: lost row", "o/r", 7)
        self.assertIn("lost row", record.call_args.args[1])


class EndTime(DrainStubs):
    def setUp(self):
        super().setUp()
        self.file = self.home / "end"

    def test_a_time_with_no_zone_is_in_the_owners_zone_and_an_unread_file_keeps_the_last_time(self):
        io, st = FakeIo([]), {"end_file": str(self.file)}
        self.file.write_text("2026-11-29 13:00")  # 18:00 UTC in New York
        with mock.patch.object(drain_io.local_config, "zone", return_value=ZoneInfo("America/New_York")):
            self.assertFalse(drain_story.past_end(io, st))
        io.clock = END_AT
        self.file.write_text("six o'clock")
        said_lines = []
        self.assertEqual([True, True], [drain_story.past_end(io, st, said_lines.append) for _ in range(2)])
        self.assertEqual(1, len(said_lines))


class StoryMoves(unittest.TestCase):
    def test_a_move_the_list_does_not_name_is_refused_and_logged_and_writes_nothing(self):
        io = mock.Mock()
        with mock.patch.object(story_state.agent_loop, "log_stage") as logged, self.assertRaises(ValueError):
            story_state.move(story_state.Story(io, 4, "open"), "building", "the drain")
        self.assertEqual("refused-move", logged.call_args.args[2])
        io.stopped.assert_not_called()
        io.set_card.assert_not_called()

    def test_a_move_to_closed_ends_the_claim_once_only_when_the_close_was_made_and_close_waits_files_the_held_story(self):
        held = (Path("/wt/1"), "why", "landed")
        for closes, was, refusal, released in (([(True, "")], "landing", "", [mock.call(1, "closed")]), ([(False, "refused")], "landing", "refused", []),
                                              ([(True, "")], "open", "", []),
                                              ([(False, "the installed checkout lacks it"), (True, "")], "landing", "", [mock.call(1, "closed")])):
            io = mock.Mock(close_by_script=mock.Mock(side_effect=closes), update_checkout=mock.Mock(return_value=True))
            self.assertEqual(refusal, story_state.move(story_state.Story(io, 1, was), "closed", "the drain", held=held), (closes, was))
            self.assertEqual(released, io.release.mock_calls, (closes, was))
        io = mock.Mock(waiting={})
        story_state.move(story_state.Story(io, 1, "landing"), "close-waits", "the drain", held=held)
        self.assertEqual(({1: held}, []), (io.waiting, io.release.mock_calls))  # the claim stays


class StopMoves(unittest.TestCase):
    def test_a_stop_for_each_reason_counts_the_story_once_comments_moves_the_card_and_ends_the_claim_unless_the_builder_acts_next(self):
        for reason in story_state.REASONS:
            for next, queued, card, released in (("owner", [mock.call(1, {"why": "w"})], "Backlog", [mock.call(1)]), ("reader", [], "Backlog", [mock.call(1)]),
                                                 ("limit", [], "Backlog", [mock.call(1)]), ("none", [], "Backlog", [mock.call(1)]), ("builder", [], "Backlog", [])):
                io = mock.Mock(stop_rows={}, claimed_at={1: 0.0})
                self.assertFalse(story_state.move(story_state.Story(io, 1, "building"), "stopped", "the drain", reason, next, "why it stopped", owner={"why": "w"}), (reason, next))
                self.assertEqual(([1], [mock.call(1, story_state.Stop(reason, next, "why it stopped"))], [mock.call(1, "why it stopped")], queued, [mock.call(1, {"status": card})], released),
                                 (list(io.stop_rows), io.stopped.mock_calls, io.comment.mock_calls, io.queue_owner.mock_calls, io.set_card.mock_calls, io.release.mock_calls), (reason, next))
                story_state.move(story_state.Story(io, 1, "building"), "stopped", "the drain", reason, next, "again")
                self.assertEqual({1: story_state.Stop(reason, next, "again")}, io.stop_rows)  # a story that stops twice counts once

    def test_limited_reads_usage_limit_stops_and_a_carried_one_is_blamed_not_limited(self):
        stop, limit = story_state.Stop("crashed", "builder"), story_state.Stop("usage-limit", "limit")
        state = {"stops": {1: stop, 2: limit, 3: limit}, "carried": {3: ""}}
        self.assertEqual(([2], [1, 3]), (drain_story.limited(state), drain_story.blamed(state)))  # a restarted drain's stop is its own to retry

    def test_a_stop_names_a_reason_and_a_next_of_the_lists_and_writes_nothing_otherwise(self):
        for reason, next in (("Landing refused: x", "reader"), ("crashed", "someone")):
            io = mock.Mock(stop_rows={})
            with self.assertRaises(ValueError):
                story_state.move(story_state.Story(io, 1, "building"), "stopped", "the drain", reason, next, "t")
            self.assertEqual(([], []), (list(io.stop_rows), io.stopped.mock_calls))

    def test_ten_different_stories_stopped_with_none_landed_end_the_drain_but_a_landing_a_limit_or_a_failing_base_does_not_count(self):
        def stops(n, **reasons):
            return {i: story_state.Stop(reasons.get(str(i), "crashed"), "builder") for i in range(n)}
        for state, told in (({"closed": [], "stops": stops(10)}, True), ({"closed": [], "stops": stops(9)}, False),
                            ({"closed": [1], "stops": stops(10)}, False), ({"closed": [], "stops": stops(10, **{"0": "usage-limit"}), "base": {1: ""}}, False),
                            ({"closed": [], "stops": stops(10, **{"0": "not-the-story"})}, True),
                            ({"closed": [], "stops": stops(10), "gone": {0: ""}, "carried": {1: ""}}, False)):
            said = []
            self.assertEqual(cmd_headsdown.STOPS_REACHED if told else "", drain_story.stops_out(state, said.append), state)
            drain_story.stops_out(state, said.append)
            self.assertEqual(1 if told else 0, len(said), state)


class CloseByScript(unittest.TestCase):
    def test_a_refused_close_leaves_the_story_open_with_one_comment_naming_the_gate(self):
        io = FakeIo([issue(1)])
        io.refuse_close, io.commit_count, build = "complete_story: #1 not completed: the evidence holds no run output.", 0, io.build
        io.build = lambda i, wt, note: io.on_main.add(1) or build(i, wt, note)  # the build leaves its commit on main, so the post-build close runs
        closed, _ = drain_story.work_story(io, issue(1), {"sessions": 0, "tokens": 0}, mock.Mock())
        self.assertFalse(closed)
        self.assertEqual([], io.closed)
        comments = [body for n, body in io.comments if n == 1]
        self.assertEqual(1, len(comments))
        self.assertIn("no run output", comments[0])
        self.assertEqual([(1, f"Close refused: {io.refuse_close}")], io.stops_logged)  # #1291: the refusal is the stopped row's reason, #1297: only one row, #1371: bug intake reads the prefix
        self.assertEqual([], io.kept)  # keep_open would log a second stopped row


class BuildStage(unittest.TestCase):
    def test_the_build_stage_carries_the_browser_instruction(self):
        self.assertIn(standard.BROWSER, standard.build_stage())
