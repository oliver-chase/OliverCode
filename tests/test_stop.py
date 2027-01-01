"""#3024: `stop` ends each live run and unloads the jobs, `resume` loads them again, and no run starts in between."""

import os
import signal
import time
from unittest import mock

from _support import HomeCase, quiet

from lib import cmd_drain, cmd_headsdown, cmd_stop, launchd, run_lock  # noqa: E402

JOBS = ["com.olivercode.maintain", "com.olivercode.gh-replay"]


class TestStop(HomeCase):
    def stop(self, alive):
        """Run stop with fake launchd, process table and signals; returns (code, signals sent, jobs unloaded)."""
        sent, unloaded = [], []
        with mock.patch.object(launchd, "supported", return_value=True), mock.patch.object(launchd, "loaded", side_effect=lambda l: l == JOBS[0]), \
                mock.patch.object(launchd, "unload", side_effect=unloaded.append), mock.patch.object(run_lock, "pid_alive", side_effect=lambda p: alive(p, sent)), \
                mock.patch.object(os, "kill", side_effect=lambda pid, sig: sent.append((pid, sig))), mock.patch.object(cmd_headsdown, "active", return_value={}):
            code, _ = quiet(cmd_stop.command_stop, wait=0, sleep=lambda s: None, labels=JOBS)
        return code, sent, unloaded

    def test_stop_ends_each_run_unloads_loaded_jobs_and_blocks_new_runs_until_resume(self):
        now = time.time()
        with mock.patch.object(run_lock, "pid_alive", return_value=True):
            run_lock.acquire("o/a", "drain a", now, pid=7001)
            run_lock.acquire("o/b", "drain b", now, pid=7002)
        gone = lambda pid, sent: (pid, signal.SIGTERM) not in sent  # noqa: E731
        code, sent, unloaded = self.stop(gone)
        self.assertEqual((0, [(7001, signal.SIGTERM), (7002, signal.SIGTERM)], [JOBS[0]]), (code, sent, unloaded))
        self.assertEqual((None, 1), (quiet(cmd_drain.take_run, None, "o/a", "drain a")[0], quiet(cmd_headsdown.start, ["o/a"])[0]))  # refused before any lock or claim
        self.assertIn("olivercode resume", run_lock.stop_refusal())
        with mock.patch.object(launchd, "load", return_value=True) as load:
            self.assertEqual(0, quiet(cmd_stop.command_resume)[0])
        load.assert_called_once_with(JOBS[0])  # only the job that was loaded before
        self.assertEqual("", run_lock.stop_refusal())

    def test_a_run_that_ignores_the_signal_is_named_and_nothing_else_is_killed(self):
        with mock.patch.object(run_lock, "pid_alive", return_value=True):
            run_lock.acquire("o/a", "drain a", time.time(), pid=7001)
        code, sent, _ = self.stop(lambda pid, sent: True)
        self.assertEqual((1, [(7001, signal.SIGTERM)]), (code, sent))

    def test_a_run_another_user_owns_is_named_as_left_running_and_stop_does_not_crash(self):
        with mock.patch.object(run_lock, "pid_alive", return_value=True):
            run_lock.acquire("o/a", "drain a", time.time(), pid=7001)
        with mock.patch.object(launchd, "supported", return_value=False), mock.patch.object(run_lock, "pid_alive", return_value=True), \
                mock.patch.object(cmd_headsdown, "active", return_value={}), mock.patch.object(os, "kill", side_effect=PermissionError(1, "Operation not permitted")):
            code, out = quiet(cmd_stop.command_stop, wait=0, sleep=lambda s: None, labels=[])
        self.assertEqual(1, code)
        self.assertIn("left running: process 7001", out)


class TestRepoStop(HomeCase):
    def test_a_repo_stop_refuses_a_start_for_eight_hours_until_resume_with_that_repo(self):
        now = time.time()
        run_lock.stop_repos(["o/a", "o/b"], now)
        self.assertIn("olivercode resume o/a", run_lock.stop_refusal("o/a"))
        self.assertEqual("", run_lock.stop_refusal("o/c"))
        with mock.patch.object(time, "time", return_value=now + 8 * 3600 + 1):
            self.assertEqual("", run_lock.stop_refusal("o/a"))  # a lapsed stop lets the start go ahead
        with mock.patch("lib.drain_io.resolve_repo", return_value=None):
            self.assertEqual(0, quiet(cmd_stop.command_resume, "o/a")[0])
            self.assertEqual(1, quiet(cmd_stop.command_resume, "o/a")[0])
        self.assertEqual(("", True), (run_lock.stop_refusal("o/a"), "o/b" in run_lock.stop_refusal("o/b")))
