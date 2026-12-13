"""drain_story: one story's work and the usage limit. Every effect is injected."""

import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from _drain_case import END_AT, DrainStubs, FakeIo, Patched, issue, state
from lib import drain_io, drain_story, story_state


class UsageLimitStop(DrainStubs):
    """#1677: a crash after another session met the usage limit restarts nothing and counts no failure."""

    def test_a_crash_after_another_session_met_the_limit_restarts_nothing_and_counts_no_failure(self):
        io, st = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "claude exited 1"}]}), {**state(), "limited": [9]}
        io.save_work = lambda wt, n: self.fail("the story did not stop for itself")
        self.assertEqual((False, 10), drain_story.work_story(io, issue(1), st, mock.Mock()))
        self.assertEqual(([1], [1], [9, 1]), (io.started, io.kept, st["limited"]))
        self.assertIn("usage limit reached in another session, so the builder was not restarted", io.comments[0][1])

class DrainCase(Patched):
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
            story_state.move(story_state.Story(io, 4, "open"), "stopped", "the drain", "crashed", "none")
        self.assertEqual("refused-move", logged.call_args.args[2])
        io.stopped.assert_not_called()
        io.set_card.assert_not_called()


class StopMoves(unittest.TestCase):
    def test_a_stop_queues_the_owner_only_when_the_owner_acts_next_and_moves_the_story_with_its_reason(self):
        for reason, next, queued in (("idle", "owner", [mock.call(1, {"why": "w"})]), ("saved-work", "reader", []), ("usage-limit", "limit", [])):
            io = mock.Mock()
            self.assertFalse(drain_story._stop(io, 1, reason, next, "why it stopped", {"why": "w"}))
            self.assertEqual((queued, [mock.call(1, "why it stopped")], [mock.call(1, stop=story_state.Stop(reason, next, "why it stopped"))]),
                             (io.queue_owner.mock_calls, io.comment.mock_calls, io.keep_open.mock_calls))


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
