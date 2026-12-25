"""Scheduled tasks and launchd jobs must name real tracked paths, a recurring task must start in a folder that exists, and health warns on three interrupted or failed runs in a row.

Every test builds its own tasks folder, LaunchAgents folder and repo under a temporary folder, so the real ones are never read.
"""

import json
import plistlib
import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, git, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import schedules  # noqa: E402


class Schedules(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self, "olivercode-schedules-", resolve=True)
        self.tasks = self.tmp / "tasks"
        self.agents = self.tmp / "agents"
        self.root = self.tmp / "Repos"
        self.tasks.mkdir()
        self.agents.mkdir()
        self.repo = scratch_repo(self.root / "shop")
        (self.repo / "run.py").write_text("print(1)\n")
        (self.repo / "loose.py").write_text("print(2)\n")
        git(self.repo, "add", "run.py")
        git(self.repo, "commit", "-qm", "init")

    def task(self, name, body):
        (self.tasks / name).mkdir()
        (self.tasks / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n{body}\n")

    def plist(self, name, label, args, **extra):
        (self.agents / name).write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": args, **extra}))

    def check(self, **kw):
        kw.setdefault("runs", {})
        kw.setdefault("archived", lambda p: None)
        with mock.patch.object(schedules, "sessions_dir", return_value=self.tmp / "sessions"):
            return schedules.check(self.tasks, self.agents, repo_root=self.root, home=self.tmp, **kw)[0]

    def test_a_recurring_task_whose_start_folder_is_missing_fails_by_name(self):
        folder = self.tmp / "sessions" / "acct" / "day"
        folder.mkdir(parents=True)
        gone, here = self.tmp / "Desktop" / "Claude", self.tmp / "work"
        here.mkdir()
        tasks = [{"id": "stuck", "displayName": "Stuck task", "enabled": True, "cronExpression": "0 9 * * *", "cwd": str(gone)},
                 {"id": "fine", "enabled": True, "cronExpression": "0 9 * * *", "cwd": str(here)},
                 {"id": "off", "enabled": False, "cronExpression": "0 9 * * *", "cwd": str(gone)},
                 {"id": "once", "enabled": True, "cronExpression": None, "cwd": str(gone)}]
        (folder / "scheduled-tasks.json").write_text(json.dumps({"scheduledTasks": tasks}))
        self.assertEqual([(f.level, f.task, f.text) for f in self.check()],
                         [("FAIL", "Stuck task", f"its start folder {gone} is missing; choose a folder with Edit on the task's page")])
        (folder / "scheduled-tasks.json").unlink()
        self.assertEqual(self.check(), [])  # no schedule file on this computer, no finding

    def test_a_path_the_task_recreates_is_not_missing_but_one_nothing_recreates_is(self):
        wt = self.tmp / "ops-wt"
        self.task("refresh", f"Step 1: git -C {self.repo} worktree add {wt} -b refresh. Step 2: cd {wt} and run.")
        self.assertFalse(self.check())
        self.task("stale", f"Step 1: cd {wt} and run.")
        self.assertEqual([(f.level, f.task, f.text) for f in self.check()], [("FAIL", "stale", f"{wt} does not exist")])

    def test_a_path_with_a_space_in_a_folder_name_is_read_whole(self):
        spaced = self.tmp / "Notes Vault" / "scripts"
        spaced.mkdir(parents=True)
        (spaced / "refresh.py").write_text("print(1)\n")
        self.task("notes", f"Run python3 {spaced}/refresh.py each morning.")
        self.assertEqual([f for f in self.check() if "does not exist" in f.text], [])

    def test_a_quoted_path_is_read_whole(self):
        cases = [("Run `~/Notes (old)/a.py` now.", "Notes (old)/a.py"),
                 ('Read "~/café menu/b.md" first.', "café menu/b.md"),
                 ("Open `~/User's Files/c.md` next.", "User's Files/c.md"),
                 ("Run `~/Notes Vault/scripts/refresh.py` each morning.", "Notes Vault/scripts/refresh.py"),
                 ("Glob `~/Notes/*.py` here.", None)]
        for text, rel in cases:
            with self.subTest(text=text):
                self.assertEqual(schedules.paths_in(text, self.tmp), [str(self.tmp / rel)] if rel else [])

    def test_launchd_paths_are_read_whole(self):
        names = ["01 - Skills", "User's Files", "café menu", "Notes (old)", "Q1, 2026", "A & B", "two  spaces",
                 "Library/Mobile Documents/com~apple~CloudDocs"]
        for i, name in enumerate(names):
            (self.tmp / name).mkdir(parents=True)
            (self.tmp / name / "run.txt").write_text("x\n")
            self.plist(f"{i}.plist", "co.mine.job", ["/bin/sh", str(self.tmp / name / "run.txt")])
        self.assertEqual(self.check(prefixes=("co.mine.",)), [])
        gone = self.tmp / "01 - Skills" / "gone.py"
        self.plist("gone.plist", "co.mine.gone", ["/bin/sh", str(gone)])
        self.assertEqual([f.text for f in self.check(prefixes=("co.mine.",))], [f"{gone} does not exist"])

    def test_retired_name_fails(self):
        self.task("old", "Read ~/Documents/old-vault and the legacy-flow folder.")
        with mock.patch.object(schedules, "settings", return_value={"retiredNames": ["legacy-flow", "Documents/old-vault"]}):
            texts = [f.text for f in self.check() if f.level == "FAIL"]
        self.assertTrue(any("Documents/old-vault" in t for t in texts))
        self.assertTrue(any("legacy-flow" in t for t in texts))

    def test_tracked_path_passes_and_untracked_script_warns(self):
        self.task("good", f"Run {self.repo}/run.py")
        self.assertEqual(self.check(), [])
        self.task("loose", f"Run {self.repo}/loose.py then read {self.repo}")
        self.assertEqual([(f.level, f.task) for f in self.check()], [("WARN", "loose")])

    def test_archived_repo_fails(self):
        self.task("good", f"Run {self.repo}/run.py")
        found = self.check(archived=lambda p: "archived")
        self.assertEqual([f.level for f in found], ["FAIL"])
        self.assertIn("archived", found[0].text)

    def test_third_party_plist_is_ignored_and_ours_is_checked(self):
        gone = str(self.tmp / "Updater" / "missing")
        self.plist("g.plist", "com.google.keystone", [gone])
        self.assertEqual(self.check(), [])
        self.plist("o.plist", "co.mine.job", ["/bin/bash", str(self.repo / "missing.sh")])
        self.assertEqual([(f.level, f.task) for f in self.check()], [("FAIL", "co.mine.job")])

    def test_label_prefix_makes_a_plist_ours(self):
        self.plist("p.plist", "co.mine.job", ["/bin/true"], WorkingDirectory="/nowhere/else")
        self.assertEqual(self.check(), [])
        self.assertEqual(len(self.check(prefixes=("co.mine.",))), 1)

    def test_three_interrupted_or_failed_runs_in_a_row_warn_but_two_or_an_ok_run_do_not(self):
        three = {"t": [schedules.Run(1, "interrupted"), schedules.Run(2, "interrupted"), schedules.Run(3, "failed")]}
        self.assertEqual(self.check(runs=three), [])  # no folder for "t": a deleted task raises no warning
        self.task("t", "nothing")
        self.assertEqual([(f.level, f.task) for f in self.check(runs=three)], [("WARN", "t")])
        self.assertEqual(self.check(runs={"t": three["t"][1:]}), [])
        mixed = {"t": [schedules.Run(1, "interrupted"), schedules.Run(2, "ok"), schedules.Run(3, "failed")]}
        self.assertEqual(self.check(runs=mixed), [])

    def test_runs_are_read_from_session_files(self):
        folder = self.tmp / "sessions" / "a" / "b"
        folder.mkdir(parents=True)
        extras = [{"lastTurnCutShort": True}, {"error": "limit"}, {"postTurnSummary": {"status_category": "blocked"}}, {"completedTurns": 1}]
        for i, extra in enumerate(extras):
            (folder / f"local_{i}.json").write_text(json.dumps({"scheduledTaskId": "x", "createdAt": i, **extra}))
        (folder / "local_9.json").write_text(json.dumps({"createdAt": 9}))
        got = schedules.task_runs(self.tmp / "sessions")
        self.assertEqual([r.state for r in got["x"]], ["interrupted", "failed", "failed", "ok"])
        (folder / "local_3.json").write_text(json.dumps({"scheduledTaskId": "x", "createdAt": 3, "completedTurns": 1, "cliSessionId": "cli-3"}))
        last = schedules.task_runs(self.tmp / "sessions")["x"][-1]
        self.assertEqual(("cli-3", schedules.Run(3, "ok")), (last.session, last))  # the session id is left out of comparison (#1696)
        self.assertIsNone(schedules.task_runs(self.tmp / "none"))


if __name__ == "__main__":
    unittest.main()
