"""`olivercode update` re-runs install after the pull.

A pull can add a skill or a Claude Code hook, and only install links those into ~/.claude.
Before update ran install, a second device pulled four new skills and had no link to them.
"""

import json
import os
import unittest
from unittest import mock

from _support import load_script, quiet

launcher = load_script("scripts/olivercode", "olivercode_update")

from lib import agent_loop, cmd_fleet, cmd_install  # noqa: E402  (load_script put scripts/ on the path)
from test_update_keeps_local_learning import Checkout, git, write  # noqa: E402


class UpdateRunsInstall(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("lib.update_state.rewritten", return_value=False)  # never realign the real checkout
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("lib.update_state.detached", return_value=False)  # a branch checkout pulls, never moves to the tag (#1611)
        patcher.start()
        self.addCleanup(patcher.stop)
        for patcher in (mock.patch("lib.gitfiles.out", return_value=""), mock.patch.object(agent_loop, "append_run_log")):
            patcher.start()  # the row's git reads would count as update's own commands (UpdateLeavesARow covers the row)
            self.addCleanup(patcher.stop)

    def run_update(self, codes):
        """codes: the exit code for pull, install and sync-hooks, in order. The clean-checkout check is
        stubbed here, since this test is about what runs after a pull (tests/test_update_keeps_local_learning.py
        covers the check)."""
        calls = []

        def fake_run(argv, **kwargs):
            calls.append("pull" if argv[:2] == ["git", "-C"] else argv[-1])
            return mock.Mock(returncode=codes[len(calls) - 1])
        with mock.patch("lib.update_state.problem", return_value=None), \
                mock.patch.object(launcher.subprocess, "run", side_effect=fake_run):
            return launcher.command_update(), calls

    def test_a_pull_is_followed_by_install_hook_sync_in_new_processes(self):
        self.assertEqual(self.run_update([0, 0, 0, 0]), (0, ["pull", "install", "sync-hooks"]))

    def test_install_and_sync_run_the_launcher_the_pull_updated(self):
        argvs = []
        with mock.patch("lib.update_state.problem", return_value=None), \
                mock.patch.object(launcher.subprocess, "run",
                                  side_effect=lambda argv, **kw: argvs.append(argv) or mock.Mock(returncode=0)):
            launcher.command_update()
        self.assertTrue(all(a[1].endswith("scripts/olivercode") for a in argvs[1:]), argvs)

    def test_a_story_makes_the_hook_sync_commit(self):
        argvs = []
        with mock.patch("lib.update_state.problem", return_value=None), \
                mock.patch.object(launcher.subprocess, "run",
                                  side_effect=lambda argv, **kw: argvs.append(argv) or mock.Mock(returncode=0)):
            launcher.command_update(story="848")
        sync = next(a for a in argvs if "sync-hooks" in a)
        self.assertEqual(sync[-3:], ["--commit", "--story", "848"])

    def test_a_failed_pull_installs_nothing(self):
        self.assertEqual(self.run_update([1, 0, 0, 0]), (1, ["pull"]))

    def test_a_failed_install_fails_the_update_after_hooks_still_sync(self):
        self.assertEqual(self.run_update([0, 1, 0, 0]), (1, ["pull", "install", "sync-hooks"]))


class UpdateLeavesARow(Checkout):
    """Each update writes one row that says how it ended, with no path, repo name or error text in it (#1731)."""

    def rows(self, check: str) -> list[dict]:
        log = self.ohome / "run-log.jsonl"
        found = [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []
        return [row for row in found if row.get("check") == check]

    def head(self) -> str:
        return git(self.clone, "rev-parse", "HEAD")

    def assert_row(self, code: int, step: str | None, before: str, after: str):
        (row,) = self.rows("update")
        self.assertEqual({"commit", "check", "code", "before", "after", "at"} | ({"step"} if step else set()), set(row))
        self.assertEqual((code, step, before, after), (row["code"], row.get("step"), row["before"], row["after"]))

    def test_an_update_that_succeeds_leaves_one_install_row_and_one_update_row_with_both_commits(self):
        before = self.head()
        self.release("skills/shipped/SKILL.md", "shipped v2")
        code, _, out = self.update()
        self.assertEqual(0, code, out)
        self.assertNotEqual(before, self.head())
        self.assert_row(0, None, before, self.head())
        (installed,) = self.rows("install")
        self.assertEqual(0, installed["code"], out)
        self.assertNotIn("step", installed)

    def test_a_refused_checkout_names_the_step_checkout_and_the_commit_that_stayed(self):
        write(self.clone, "skills/shipped/SKILL.md", "mine")
        head = self.head()
        self.assertEqual(1, self.update()[0])
        self.assert_row(1, "checkout", head, head)
        self.assertEqual([], self.rows("install"))

    def run_stubbed(self, codes: dict) -> int:
        """update with git run for real and each named command, `pull`, `install` or `sync-hooks`, ending with its code or raising it."""
        real_run = cmd_fleet.subprocess.run

        def fake_run(argv, **kwargs):
            name = "pull" if "pull" in argv else argv[2] if argv[0] != "git" else ""
            if not name:
                return real_run(argv, **kwargs)
            result = codes.get(name, 0)
            if isinstance(result, BaseException):
                raise result
            return mock.Mock(returncode=result)
        with mock.patch.object(cmd_fleet.subprocess, "run", side_effect=fake_run):
            return quiet(cmd_fleet.command_update, self.clone)[0]

    def test_each_later_failure_names_its_step_and_the_first_one_wins(self):
        head = self.head()
        for codes, code, step in (({"pull": 128}, 128, "pull"), ({"install": 1}, 1, "install"), ({"sync-hooks": 2}, 2, "sync-hooks"),
                                  ({"install": 1, "sync-hooks": 2}, 1, "install")):
            (self.ohome / "run-log.jsonl").unlink(missing_ok=True)
            self.assertEqual(code, self.run_stubbed(codes))
            self.assert_row(code, step, head, head)

    def test_a_step_that_raises_still_leaves_its_row(self):
        head = self.head()
        with self.assertRaises(OSError):
            self.run_stubbed({"install": OSError("secret path")})
        self.assert_row(1, "install", head, head)
        self.assertNotIn("secret", (self.ohome / "run-log.jsonl").read_text())

    def test_a_log_that_cannot_be_written_changes_neither_the_exit_status_nor_the_output(self):
        write(self.clone, "skills/shipped/SKILL.md", "mine")
        expected = self.update()
        blocked = self.ohome / "not-a-folder"
        blocked.write_text("")
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(blocked)}):
            self.assertEqual(expected, self.update())


if __name__ == "__main__":
    unittest.main()
