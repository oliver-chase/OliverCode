"""Daily maintenance prunes what runs leave and reports the rest (#1671). Every test builds its own folders and fake commands, so nothing on this computer
is measured or removed."""

import fcntl
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

for _folder in (Path(__file__).resolve().parent, Path(__file__).resolve().parent.parent / "scripts"):
    sys.path.insert(0, str(_folder))
from _support import git, git_env, quiet, scratch_repo, temp_dir  # noqa: E402
from lib import (  # noqa: E402
    failure_log, gitfiles, maintain, maintain_state, owner_queue,
    run_scope, process_table, storage
)

DAY = 86400
GB = 1024 ** 3


class Case(unittest.TestCase):
    """A HOME, OliverCode home and settings file of the test's own, and a holder check that finds nothing held."""

    def setUp(self):
        self.tmp = temp_dir(self, resolve=True)
        self.user, self.home = self.tmp / "user", self.tmp / "oc-home"
        self.user.mkdir()
        self.home.mkdir(mode=0o700)
        self.settings = self.tmp / "local.json"
        self.settings.write_text("{}")
        self.patch(mock.patch.dict(os.environ, git_env(HOME=str(self.user), OLIVERCODE_HOME=str(self.home), OLIVERCODE_LOCAL_CONFIG=str(self.settings),
                                                       OLIVERCODE_FAILURE_LOG=str(self.home / "failures.log")), clear=True))
        self.held = self.patch(mock.patch.object(run_scope, "held", return_value=set()))
        self.free = self.patch(mock.patch.object(storage, "free_bytes", return_value=100 * GB))  # room by default, so no test reads the real disk

    def patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def later(self, days):
        """Make everything the test built `days` old."""
        at = time.time() + days * DAY
        self.patch(mock.patch.object(storage, "time", mock.Mock(time=lambda: at)))

    def file(self, path, text="x"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class Prune(Case):
    def setUp(self):
        super().setUp()
        self.land, self.trees = self.home / "land", self.tmp / "_worktrees"
        self.land.mkdir()
        self.trees.mkdir()
        origin = scratch_repo(self.tmp / "origin.git", bare=True, branch="main")
        self.repo = scratch_repo(self.tmp / "shop", branch="main")
        self.file(self.repo / ".gitignore", ".env\ncache/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "x")
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "push", "-q", "origin", "main")

    def base(self, name="shop-base-ab_9cd0e", *add):
        path = self.trees / name
        git(self.repo, "worktree", "add", "-q", *(add or ("--detach",)), str(path), *(() if add else ("origin/main",)))
        return path

    def prune(self, fix=True):
        return storage.prune(fix, self.land, self.trees)

    def listed(self):
        return git(self.repo, "worktree", "list", "--porcelain").stdout

    def test_an_old_land_log_of_either_name_is_removed_and_counted(self):
        logs = [self.file(self.land / "land-shop-12.log"), self.file(self.land / "land-my-shop-3.log"), self.file(self.land / "land14.log")]
        free_locks = [self.file(self.land / f"{stem}.lock") for stem in ("land-shop-12", "land14")]
        held_lock = self.file(self.land / "land-my-shop-3.lock")
        handle = held_lock.open("r+")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a land still holds this lock
        self.later(15)
        [problem] = self.prune()
        self.assertEqual((True, "3 old land log(s) removed: land-my-shop-3.log, land-shop-12.log, land14.log"), (problem.fixed, problem.text))
        self.assertEqual("3 old land log(s): land-my-shop-3.log, land-shop-12.log, land14.log", problem.removed)
        self.assertFalse(any(p.exists() for p in logs))
        self.assertFalse(any(p.exists() for p in free_locks))  # a free lock goes too
        self.assertTrue(held_lock.exists())  # a lock a land still holds stays
        self.assertEqual([], self.prune())

    def test_an_old_log_with_another_name_a_folder_and_a_link_stay(self):
        names = ["land-shop.log", "land-12.log", "land.log", "notes-shop-12.md",
                 "land-shop-12.log.1", "myland-shop-12.log"]
        for name in names:
            self.file(self.land / name)
        (self.land / "land-shop-7.log").mkdir()
        outside = self.file(self.tmp / "outside.log")
        (self.land / "land-shop-8.log").symlink_to(outside)
        self.later(15)
        self.assertEqual([], self.prune())
        self.assertEqual(sorted([*names, "land-shop-7.log", "land-shop-8.log"]), sorted(p.name for p in self.land.iterdir()))
        self.assertTrue(outside.exists())

    def test_a_log_changed_within_14_days_stays(self):
        log = self.file(self.land / "land14.log")
        self.later(14 - 60 / DAY)  # a minute short of 14 days
        self.assertEqual([], self.prune())
        self.assertTrue(log.exists())
        self.later(14 + 60 / DAY)  # a minute past
        self.prune()
        self.assertFalse(log.exists())

    def test_a_clean_base_worktree_on_an_origin_commit_is_removed_through_the_one_rule(self):
        tree = self.base()
        self.file(tree / "cache" / "built", "ignored and not local")
        self.later(4)
        with mock.patch.object(gitfiles, "run", wraps=gitfiles.run) as ran:
            [problem] = self.prune()
        self.assertEqual((True, "1 base worktree(s) left behind removed: shop-base-ab_9cd0e"), (problem.fixed, problem.text))
        self.assertFalse(tree.exists())
        self.assertNotIn(tree.name, self.listed())
        removals = [c.args for c in ran.call_args_list if c.args[1:3] == ("worktree", "remove")]
        self.assertEqual([(self.repo, "worktree", "remove", "--force", str(tree))], removals)

    def test_a_base_worktree_younger_than_3_days_stays(self):
        tree = self.base()
        self.later(3 - 60 / DAY)  # a minute short of 3 days
        self.assertEqual([], self.prune())
        self.assertTrue(tree.exists())
        self.later(3 + 60 / DAY)  # a minute past
        self.prune()
        self.assertFalse(tree.exists())

    def test_a_base_worktree_with_a_change_an_untracked_file_or_a_local_file_stays(self):
        untracked, local, changed = self.base("shop-base-aaaaaaaa"), self.base("shop-base-bbbbbbbb"), self.base("shop-base-cccccccc")
        self.file(untracked / "notes.txt")
        self.file(local / ".env")
        self.file(changed / ".gitignore", "other\n")
        self.later(4)
        self.assertEqual([], self.prune())
        self.assertTrue(all(p.exists() for p in (untracked, local, changed)))

    def test_a_commit_no_origin_branch_holds_or_a_checked_out_branch_stays(self):
        ahead, branch = self.base("shop-base-aaaaaaaa"), self.base("shop-base-bbbbbbbb", "-b", "story/1")
        git(ahead, "commit", "-q", "--allow-empty", "-m", "only here")
        self.later(4)
        self.assertEqual([], self.prune())
        self.assertTrue(ahead.exists() and branch.exists())

    def test_any_other_name_a_plain_folder_and_a_link_stay(self):
        others = [self.base(name) for name in ("shop-12", "other-base-aaaaaaaa", "shop-base-short", "shop-base-ABCDEFGH")]
        plain = self.file(self.trees / "shop-base-plainone" / "file").parent
        elsewhere = self.tmp / "elsewhere" / "shop-base-linkedto"
        git(self.repo, "worktree", "add", "-q", "--detach", str(elsewhere), "origin/main")
        (self.trees / "shop-base-linklink").symlink_to(elsewhere)
        self.later(4)
        self.assertEqual([], self.prune())
        self.assertTrue(all(p.exists() for p in (*others, plain, elsewhere)))
        self.assertTrue((self.trees / "shop-base-linklink").is_symlink())

    def test_a_held_entry_stays_and_one_held_just_before_its_removal_stays_too(self):
        log, tree = self.file(self.land / "land14.log"), self.base()
        self.later(15)
        self.held.side_effect = lambda paths: set(paths)
        self.assertEqual([], self.prune())
        self.held.side_effect = lambda paths: set() if self.held.call_count % 2 else set(paths)  # free when listed, held when judged again
        self.held.reset_mock()
        self.assertEqual([], self.prune())
        self.assertTrue(log.exists() and tree.exists())

    def test_an_entry_changed_after_it_was_listed_stays(self):
        tree = self.base()
        self.later(4)
        self.held.side_effect = lambda paths: self.file(tree / "new.txt") and set() if self.held.call_count == 2 else set()
        self.assertEqual([], self.prune())
        self.assertTrue(tree.exists())

    def test_when_the_holder_check_fails_nothing_is_removed_and_the_report_says_why(self):
        log, tree = self.file(self.land / "land14.log"), self.base()
        self.later(15)
        self.held.side_effect = OSError("lsof exited 1")
        problems = self.prune()
        self.assertEqual(["1 old land log(s) kept, because the check for processes that hold an entry failed: lsof exited 1",
                          "1 base worktree(s) left behind kept, because the check for processes that hold an entry failed: lsof exited 1"],
                         [p.text for p in problems])
        self.assertEqual([False, False], [p.fixed for p in problems])
        self.assertTrue(log.exists() and tree.exists())

    def test_check_only_names_the_count_and_size_and_removes_nothing(self):
        logs = [self.file(self.land / f"land{day}.log", "x" * 1024) for day in range(14, 20)]  # six: the text names four and says and more
        tree = self.base()
        self.later(15)
        old, left = self.prune(fix=False)
        self.assertEqual((True, False, "6 old land log(s) (6.0 KB): land14.log, land15.log, land16.log, land17.log and more"), (old.fixable, old.fixed, old.text))
        self.assertEqual(0, quiet(maintain.report, [old, left], False)[0])
        self.assertEqual([], failure_log.entries())
        self.assertRegex(left.text, r"^1 base worktree\(s\) left behind \([\d.]+ (B|KB)\): shop-base-ab_9cd0e$")
        self.assertTrue(all(p.exists() for p in (*logs, tree)))

    def test_old_restore_and_audit_state_go_by_age_and_rescued_patches_only_with_an_age_set(self):
        state = [self.file(self.home / "wip-restore" / "a" / "f"), self.file(self.home / "audits" / "sessions" / "s.json"),
                 self.file(self.home / "audits" / "repo" / "runs" / "r.json")]
        keep = self.file(self.home / "audits" / "repo" / "AUDIT-FINDINGS.json")
        patch = self.file(self.home / "rescued" / "story-1.patch")
        work = self.file(self.home / "work" / "w")  # its row holds work, so no age alone removes it
        self.later(15)
        storage.prune(True, self.land, self.tmp / "trees")
        self.assertEqual([True, True, True], [p.exists() for p in state])  # under 30 days
        self.later(31)
        storage.prune(True, self.land, self.tmp / "trees")
        self.assertEqual(([False] * 3, True, True), ([p.exists() for p in state], keep.exists(), patch.exists() and work.exists()))
        self.settings.write_text('{"rescuedDays": 60}')
        storage.prune(True, self.land, self.tmp / "trees")
        self.assertTrue(patch.exists())  # 31 days old, under the 60 set
        self.later(61)
        storage.prune(True, self.land, self.tmp / "trees")
        self.assertFalse(patch.exists())

    def test_a_log_that_cannot_be_removed_is_named(self):
        self.file(self.land / "land14.log")
        self.later(15)
        self.land.chmod(0o500)
        self.addCleanup(self.land.chmod, 0o700)
        [problem] = self.prune()
        self.assertEqual((False, "1 old land log(s) could not be removed: land14.log"), (problem.fixed, problem.text))


class Sizes(Case):
    def setUp(self):
        super().setUp()
        self.base, self.repos = self.tmp / "tmp", self.tmp / "repos"
        self.patch(mock.patch.object(run_scope, "BASE", str(self.base)))

    def test_each_folder_that_exists_is_reported_with_its_size_and_none_is_removed_counted_or_queued(self):
        support = self.user / "Library" / "Application Support" / "Claude"
        folders = [self.user / ".npm", storage.tool_cache("pip"), storage.tool_cache("brew"), self.user / ".cache",
                   self.base / f"claude-{os.getuid()}", self.user / ".claude" / "projects", support / "side-session-notes", self.home / "backups",
                   self.user / "Library" / "Caches"]
        files = [self.file(folder / "kept", "x" * 2048) for folder in folders]
        files += [self.file(self.repos / name / "__pycache__" / "a.pyc", "x" * 1024) for name in ("shop", "site")]
        found = storage.sizes(self.repos)
        texts = "\n".join(p.text for p in found)
        for folder in folders:
            if any(folder != other and folder.is_relative_to(other) for other in folders):  # a folder inside a listed one has no line of its own (#1906)
                self.assertNotIn(f": {folder} holds", texts)
            else:
                self.assertRegex(texts, rf"(?m): {folder} holds [\d.]+ KB$")
        self.assertIn(f"Python cache folders: 2 under {self.repos} hold 2.0 KB", texts)
        self.assertNotIn(".cargo", texts)  # a folder that does not exist has no line
        code, out = quiet(maintain.report, found, True)
        self.assertEqual((0, ""), (code, out))
        log = (self.home / "maintenance.log").read_text()
        self.assertEqual(len(found), log.count("[REPORTED] storage:"))
        self.assertEqual([], failure_log.entries())
        self.assertEqual([], owner_queue.items())
        self.assertTrue(all(f.exists() for f in files))

    def test_under_the_floor_after_the_cleanups_one_line_says_builders_cannot_start_and_names_the_three_largest(self):
        self.free.return_value = 9 * GB
        self.file(self.user / ".npm" / "a", "x" * 5000)
        scratch = self.file(self.base / f"claude-{os.getuid()}" / "a", "x" * 3000).parent
        self.file(self.user / ".cache" / "a", "x" * 1000)  # the smallest of four, so it is not named
        self.file(self.repos / "shop" / "__pycache__" / "a.pyc", "x" * 2000)
        [cannot] = [p.text for p in storage.sizes(self.repos) if p.text.startswith("Builders cannot start")]
        self.assertEqual(f"Builders cannot start: the disk that holds the worktrees has 9.0 GB free, under 10.0 GB. Largest measured: "
                         f"package or tool cache: {self.user / '.npm'} 4.9 KB; Claude Code scratchpads: {scratch} 2.9 KB; "
                         f"Python cache folders: 1 under {self.repos} 2.0 KB",
                         cannot)

    def test_backups_drop_only_a_replaced_copy_and_keep_every_cut_of_a_log_and_each_run_log_until_they_are_old(self):
        backups = self.home / "backups"
        stamps = (1700000000000000001, 1700000000000000002)
        cuts = [self.file(backups / f"failures.log.{n}", f"cut {n}") for n in stamps]  # each holds lines no other copy has
        run_log = self.file(backups / "run-log.jsonl.1700000000")
        old, new = (self.file(backups / f"state.json.2026-0{n}-01") for n in (1, 2))
        for age, path in enumerate((old, *cuts, run_log, new)):
            os.utime(path, (time.time() - 100 - age, time.time() - 100 + age))  # strictly in this order, the replacing copy last
        landed = self.file(backups / "branches" / f"shop-{'a' * 12}.bundle")
        unsent = self.file(backups / f"shop-{time.time_ns()}.bundle")
        other = self.file(backups / f"unknown-{'b' * 12}.bundle")

        def git_says(repo, *args, **kw):
            if args[0] == "bundle":
                return subprocess.CompletedProcess(args, 0, f"{'1' * 40 if args[2] == str(landed) else '2' * 40} refs/x\n", "")
            return subprocess.CompletedProcess(args, 0, "refs/remotes/origin/main\n" if args[2] == "1" * 40 else "", "")

        with mock.patch.object(storage.gitfiles, "run", side_effect=git_says):
            storage.sizes(self.repos, fix=True, repos=[self.repos / "shop"])
        self.assertEqual([False, True, True, True, True], [p.exists() for p in (old, *cuts, run_log, new)])
        self.assertEqual([False, True, True], [p.exists() for p in (landed, unsent, other)])  # a commit found nowhere else, or a repo not known, is kept
        self.later(15)
        storage.sizes(self.repos, fix=True)
        self.assertEqual([False, False, False, True], [p.exists() for p in (*cuts, new, run_log)])  # past 14 days a copy goes, a run log never

    def test_nothing_that_exists_means_no_line(self):
        self.home.rmdir()
        self.assertEqual([], storage.sizes(self.repos))

    def test_a_folder_that_cannot_be_read_in_full_reads_unknown(self):
        locked = self.file(self.user / ".npm" / "locked" / "file").parent
        compiled = self.file(self.repos / "shop" / "private" / "file").parent
        for folder in (locked, compiled):
            folder.chmod(0)
            self.addCleanup(folder.chmod, 0o700)
        self.assertIsNone(storage.measure(self.user / ".npm"))
        texts = [p.text for p in storage.sizes(self.repos)]
        self.assertIn(f"package or tool cache: {self.user / '.npm'} holds unknown", texts)
        self.assertIn(f"Python cache folders: 0 under {self.repos} hold unknown", texts)

    def test_no_link_is_followed(self):
        outside = self.file(self.tmp / "outside" / "big", "x" * 5000).parent
        self.file(self.user / ".npm" / "own", "x" * 10)
        (self.user / ".npm" / "way").symlink_to(outside)
        self.assertLess(storage.measure(self.user / ".npm"), 5000)
        (self.user / ".cache").symlink_to(outside)
        self.assertIsNone(storage.measure(self.user / ".cache"))


class ToolCaches(Case):
    """Fake npm, python3 and brew on PATH record their arguments. npm's also empties its fake cache, as the real command would."""

    def setUp(self):
        super().setUp()
        bin_dir, self.calls = self.tmp / "bin", self.tmp / "calls"
        for name in ("npm", "python3", "brew"):
            empty = f'/bin/rm "{storage.tool_cache("npm")}/big"\n' if name == "npm" else ""
            self.file(bin_dir / name, f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\n{empty}').chmod(0o755)
        os.environ["PATH"] = str(bin_dir)
        self.processes()

    def processes(self, *commands, error=None):
        """The process list holds these commands, or cannot be read."""
        rows = {n: (1, n, command.split()[0]) for n, command in enumerate(commands or ("/sbin/launchd",), 100)}
        lines = dict(zip(rows, commands or ("/sbin/launchd",)))
        self.patch(mock.patch.object(process_table, "table", side_effect=error, return_value=rows))
        self.patch(mock.patch.object(process_table, "commands", return_value=lines))

    def cache(self, tool, size=3 * GB):
        big = self.file(storage.tool_cache(tool) / "big", "")
        os.truncate(big, size)  # sparse: it takes no room on the disk
        return big

    def choose(self, *tools):
        self.settings.write_text(json.dumps({"clearToolCaches": list(tools)}))

    def ran(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_each_chosen_cache_over_2_gb_gets_its_own_command_and_the_size_before_and_after(self):
        for tool in ("npm", "pip", "brew"):
            self.cache(tool)
        self.choose("npm", "pip", "brew")
        found = storage.clear_tool_caches(True)
        self.assertEqual(["npm cache clean --force", "python3 -m pip cache purge", "brew cleanup"], self.ran())
        self.assertEqual("npm cache: 3.0 GB before and 0 B after `npm cache clean --force`", found[0].text)
        self.assertEqual({maintain.STORAGE_STEP}, {p.step for p in found})
        self.assertEqual([True] * 3, [p.fixed for p in found])
        self.assertEqual(found[0].text, found[0].removed)
        self.assertTrue((storage.tool_cache("pip") / "big").exists())  # only the tool deletes: the fake pip left its file
        self.assertEqual(0, quiet(maintain.report, found, True)[0])

    def test_under_the_floor_a_chosen_cache_is_cleared_whatever_its_size_and_the_line_gives_the_free_space(self):
        self.cache("npm", 1024)
        self.choose("npm")
        self.free.side_effect = [9 * GB, 14 * GB]  # read before the cleanup, then after it
        [found] = storage.clear_tool_caches(True)
        self.assertEqual(["npm cache clean --force"], self.ran())
        self.assertEqual("npm cache: 1.0 KB before and 0 B after `npm cache clean --force`; free space 9.0 GB before and 14.0 GB after", found.text)

    def test_only_a_chosen_tool_over_2_gb_is_cleared(self):
        self.cache("npm")  # not chosen
        self.cache("pip", 2 * GB)  # at the limit: kept
        self.cache("brew", 2 * GB + 1)  # a byte over: cleared
        self.choose("pip", "brew")
        storage.clear_tool_caches(True)
        self.assertEqual(["brew cleanup"], self.ran())

    def test_check_only_runs_no_command(self):
        self.cache("npm")
        self.choose("npm")
        self.assertEqual([], storage.clear_tool_caches(False))
        self.assertEqual([], self.ran())

    def test_a_run_in_progress_stops_every_cleanup_and_the_report_says_why(self):
        self.cache("npm")
        self.choose("npm")
        for command in ("/usr/bin/python3 /x/scripts/olivercode drain shop", "/usr/bin/python3 /x/scripts/olivercode dispatch 4",
                        "/usr/bin/python3 /x/scripts/olivercode land /x/tree 4", "/bin/bash scripts/validate.sh", "/usr/bin/python3 -m unittest -q"):
            with self.subTest(command=command):
                self.processes(command)
                [problem] = storage.clear_tool_caches(True)
                self.assertRegex(problem.text, r"^npm cache of 3\.0 GB not cleared, because .+ is running \(process 100\)$")
                self.assertEqual(maintain.STORAGE_STEP, problem.step)
        self.assertEqual([], self.ran())

    def test_an_open_claude_session_is_not_such_a_run(self):
        self.cache("npm")
        self.choose("npm")
        self.processes("/usr/local/bin/claude --resume")
        storage.clear_tool_caches(True)
        self.assertEqual(["npm cache clean --force"], self.ran())

    def test_a_process_list_that_cannot_be_read_stops_the_cleanup(self):
        self.cache("npm")
        self.choose("npm")
        self.processes(error=subprocess.CalledProcessError(1, "ps"))
        [problem] = storage.clear_tool_caches(True)
        self.assertIn("not cleared, because the process list cannot be read", problem.text)
        self.assertEqual([], self.ran())

    def test_a_cache_whose_size_is_unknown_is_not_cleared(self):
        locked = self.cache("npm").parent / "locked"
        locked.mkdir(mode=0)
        self.addCleanup(locked.chmod, 0o700)
        self.choose("npm")
        [problem] = storage.clear_tool_caches(True)
        self.assertIn("is unknown", problem.text)
        self.assertEqual([], self.ran())

    def test_a_command_that_fails_is_a_failure(self):
        self.cache("brew")
        self.choose("brew")
        self.file(self.tmp / "bin" / "brew", "#!/bin/sh\necho broken >&2\nexit 3\n")
        size, problem = storage.clear_tool_caches(True)
        self.assertEqual("brew cache: 3.0 GB before and 3.0 GB after `brew cleanup`", size.text)
        self.assertEqual((False, "", "`brew cleanup` failed: exit 3 broken"), (problem.fixed, problem.removed, problem.text))
        self.assertEqual(1, quiet(maintain.report, [size, problem], True)[0])
        notes = failure_log.log_path().with_name("health-notes.log")
        self.assertIn("`brew cleanup` failed", notes.read_text(encoding="utf-8"))


class Retention(Case):
    LOG = "line\n" * (storage.REPO_LOG_BYTES // 5 + 300)  # more than the cut keeps

    def retain(self, fix):
        return storage.prune(fix, self.land, self.tmp / "trees", [self.repo])

    def setUp(self):
        super().setUp()
        self.land = self.tmp / "land"
        self.land.mkdir()
        self.repo = scratch_repo(self.tmp / "shop", branch="main")
        self.file(self.repo / ".gitignore", "*.log\n")
        retention = {"retention": [{"path": "data/clips/work", "days": 7}]}
        self.file(self.repo / "docs" / "backlog-config.json", json.dumps(retention))
        self.work = self.repo / "data" / "clips" / "work"
        self.file(self.work / "kept.mp4")  # tracked, so git owns it and it stays
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "x")

    def test_declared_entries_and_ignored_logs_are_enforced_and_each_repo_gets_its_bytes(self):
        clip = self.file(self.work / "clip.mp4", "x" * 1000)
        fresh = self.file(self.work / "day" / "new.mp4")
        log = self.file(self.repo / "server.log", self.LOG)
        size = log.stat().st_size
        self.later(8)
        # changed today, so its folder stays
        os.utime(fresh, (time.time() + 8 * DAY, time.time() + 8 * DAY))
        problem = self.retain(True)[-1]
        self.assertEqual((storage.LEFT_STEP, True), (problem.step, problem.fixed))
        self.assertFalse(clip.exists())
        self.assertEqual((True, True), (fresh.exists(), (self.work / "kept.mp4").exists()))
        self.assertTrue(log.read_text().endswith("line\n"))
        self.assertLessEqual(log.stat().st_size, storage.REPO_LOG_BYTES)
        self.assertEqual(f"shop: {storage.readable(1000 + size - log.stat().st_size)} freed by retention", problem.text)
        self.assertEqual([], self.retain(True))

    def test_a_log_written_within_the_hour_is_not_cut(self):
        log = self.file(self.repo / "server.log", self.LOG)
        size = log.stat().st_size
        self.assertEqual([], self.retain(True))
        self.assertEqual(size, log.stat().st_size)

    def test_check_only_names_each_repos_reclaimable_bytes_and_changes_nothing(self):
        clip = self.file(self.work / "clip.mp4", "x" * 1000)
        log = self.file(self.repo / "server.log", self.LOG)
        size = log.stat().st_size
        self.later(8)
        problem = self.retain(False)[-1]
        self.assertEqual((storage.STORAGE_STEP, False), (problem.step, problem.fixed))
        self.assertEqual(f"shop: {storage.readable(1000 + size - storage.REPO_LOG_BYTES)} reclaimable by retention", problem.text)
        self.assertEqual((True, size), (clip.exists(), log.stat().st_size))

    def test_retention_refuses_a_path_at_the_repo_root_outside_it_or_under_git(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        for path in (".", str(outside), ".git/objects"):
            with self.subTest(path):
                retention = {"retention": [{"path": path, "days": 7}]}
                self.file(self.repo / "docs" / "backlog-config.json", json.dumps(retention))
                problems = self.retain(True)
                self.assertTrue(any("not a folder of the repo" in p.text for p in problems))

    def test_old_locks_and_outputs_in_land_are_removed(self):
        left = [self.file(self.land / "land-shop-1.lock", "x"), self.file(self.land / "out-1.txt", "output")]
        self.later(15)
        problems = storage.prune(True, self.land, self.tmp / "trees")
        self.assertTrue(any("lock or output" in p.text for p in problems))
        self.assertFalse(any(p.exists() for p in left))


class DailyRun(Case):
    def test_only_a_run_with_no_home_folder_prunes_clears_and_measures(self):
        limits = {"stateLogBytes": 0}
        with mock.patch.object(maintain_state, "sweep_test_leftovers", return_value=[]), \
                mock.patch.object(storage, "prune", return_value=[]) as prune, mock.patch.object(storage, "clear_tool_caches", return_value=[]) as clear, \
                mock.patch.object(storage, "sizes", return_value=[]) as sizes, \
                mock.patch.object(maintain_state.placement, "config", return_value=mock.Mock(root=self.tmp, worktrees=self.tmp / "_worktrees")):
            maintain_state.check_state(True, self.home, limits)
            self.assertEqual([0, 0, 0], [prune.call_count, clear.call_count, sizes.call_count])
            maintain_state.check_state(True, limits=limits)
        prune.assert_called_once_with(True, self.home / "land", self.tmp / "_worktrees", [])
        clear.assert_called_once_with(True)
        sizes.assert_called_once_with(self.tmp, True, [])
