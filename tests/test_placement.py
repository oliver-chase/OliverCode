"""Tests for scripts/lib/placement.py, scripts/lib/placement_gate.py, scripts/hooks/placement_guard.py and the place and clean commands."""

import json
import os
import shlex
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, git, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_land, maintain, placement, placement_gate, repo_gates  # noqa: E402

GUARD = REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py"


def make_config(root, watch, allow=()):
    return placement.Config(root=root, worktrees=root / placement.WORKTREES, archive=root / "_archive",
                            watch=list(watch), allow=list(allow))


class TestWorktreeHooks(unittest.TestCase):
    """#786: a new story worktree accepts its first commit with hooks set."""

    def setUp(self):
        self.root = temp_dir(self, resolve=True) / "Repos"
        self.repo = scratch_repo(self.root / "app")
        hook = self.repo / ".githooks" / "pre-commit"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o755)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "gates")
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        git(self.repo, "config", "--worktree", "core.hooksPath", ".githooks")
        self.cfg = make_config(self.root, [])

    def test_a_hand_made_worktree_is_named_with_the_fix_and_the_fix_makes_it_commit(self):
        wt = self.cfg.worktrees / "app-1"
        git(self.repo, "worktree", "add", "-q", str(wt), "-b", "story/1")
        git(wt, "config", "--worktree", "--unset", "core.hooksPath")  # git copies the main checkout's setting into a new worktree only on some setups
        (found,) = placement.findings(self.cfg)
        self.assertEqual(("worktree-hooks", wt), (found.kind, found.path))
        self.assertIn(f'olivercode worktree fix "{wt}"', found.fix)
        self.assertEqual([], cmd_land.prepare_worktree(wt))
        self.assertEqual("", repo_gates.gate_problem(wt))
        self.assertEqual([], placement.findings(self.cfg))

    def test_the_sanctioned_command_makes_a_worktree_that_is_ready_to_commit(self):
        wt = self.cfg.worktrees / "app-2"
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual([], cmd_land.add_worktree(self.repo, wt, "2"))
        self.assertEqual(".githooks", git(wt, "config", "--get", "core.hooksPath").stdout.strip())
        self.assertEqual("", repo_gates.gate_problem(wt))

    def test_a_worktree_that_cannot_be_made_names_why(self):
        (problem,) = cmd_land.add_worktree(self.repo, self.cfg.worktrees / "app-3", "3", "origin/nothing")
        self.assertIn("was not created", problem)


class TestFindings(unittest.TestCase):
    def setUp(self):
        base = temp_dir(self, resolve=True)
        self.root = base / "Repos"
        self.root.mkdir()
        self.other = base / "Developer"
        self.other.mkdir()
        self.cfg = make_config(self.root, [self.other])

    def test_a_repo_outside_the_root_is_reported_with_its_destination(self):
        scratch_repo(self.other / "stray")
        (found,) = placement.findings(self.cfg)
        self.assertEqual(("repo", self.other / "stray"), (found.kind, found.path))
        self.assertIn(str(self.root / "stray"), found.fix)

    def test_an_allowed_checkout_outside_the_root_passes(self):
        scratch_repo(self.other / "vault")
        self.cfg.allow = [self.other / "vault"]
        self.assertEqual([], placement.findings(self.cfg))

    def test_watch_roots_null_reads_the_defaults_and_a_list_is_read_as_given_and_worktrees_go_where_spotlight_skips(self):
        for value, expect in ((None, [Path.home() / d for d in ("Developer", "Desktop", "Documents")]), ([], []), (["~/x"], [Path.home() / "x"])):
            with self.subTest(value=value):
                local = self.root / "local.json"
                local.write_text(json.dumps({"watchRoots": value, "repoRoot": str(self.root)}))
                with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(local)}):
                    self.assertEqual(expect, placement.config().watch)
                    self.assertEqual(self.root / "_worktrees.noindex", placement.config().worktrees)  # #2423

    def test_a_repo_with_no_origin_spends_no_call(self):
        scratch_repo(self.other / "bare")
        with mock.patch.object(placement.gh_budget, "reserve_call") as reserve:
            self.assertTrue(placement._open_pr(self.other / "bare", "story/1"))
        reserve.assert_not_called()

    def test_a_backup_folder_in_the_root_is_reported(self):
        (self.root / "app-backup-1106").mkdir()
        (found,) = placement.findings(self.cfg)
        self.assertEqual("backup", found.kind)

    def test_the_archive_folder_is_the_home_for_backups(self):
        (self.root / "_archive" / "app-backup-1106").mkdir(parents=True)
        self.assertEqual([], placement.findings(self.cfg))

    def test_reading_findings_gives_each_run_folder_the_never_index_marker(self):
        folders = [self.cfg.worktrees, self.root / placement.LEGACY_WORKTREES, Path(os.environ["OLIVERCODE_HOME"])]
        for folder in folders:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / placement.NEVER_INDEX).unlink(missing_ok=True)  # the home is shared, so an earlier test may have marked it
        placement.findings(self.cfg)
        self.assertTrue(all((f / placement.NEVER_INDEX).is_file() for f in folders))

    def test_a_worktree_is_reported_unless_it_sits_in_a_worktree_folder(self):
        repo = scratch_repo(self.root / "app")
        git(repo, "commit", "--allow-empty", "-q", "-m", "x")
        for folder, branch, reported in (
                (self.root / "app-wt", "side", True),  # beside the repo
                (repo / ".claude" / "worktrees" / "agent-1", "agent", False),  # a subagent's, under the repo's .claude folder
                (self.root / "_worktrees.noindex" / "wt-in-folder", "folder", False),
                (self.root / "_worktrees" / "wt-in-older-folder", "older", False)):  # #2423: maintain moves it
            with self.subTest(folder=folder):
                folder.parent.mkdir(parents=True, exist_ok=True)
                git(repo, "worktree", "add", "-q", str(folder), "-b", branch)
                kinds = [(f.kind, f.path.name) for f in placement.findings(self.cfg)]
                self.assertEqual(reported, ("worktree", folder.name) in kinds)

    def test_one_reading_reads_the_worktree_list_once_and_outside_it_each_call_reads(self):
        with mock.patch.object(placement, "_read_worktrees", return_value=[]) as read:
            with placement.one_reading():
                placement.worktrees(self.cfg), placement.worktrees(), placement.worktrees(self.cfg)
            self.assertEqual(1, read.call_count)
            placement.worktrees(self.cfg)
            self.assertEqual(2, read.call_count)

    def test_a_worktree_the_clean_removes_leaves_the_shared_list(self):
        gone, kept = (mock.Mock(path=Path("/x") / n, merged=True, dirty=n == "kept", common=Path("/x")) for n in ("gone", "kept"))
        with mock.patch.object(placement, "_read_worktrees", return_value=[gone, kept]), \
                mock.patch.object(placement, "_runs_olivercode", return_value=False), mock.patch.object(placement, "held_reason", return_value=""), \
                mock.patch.object(placement.gitfiles, "run", return_value=mock.Mock(returncode=0)), \
                placement.one_reading():
            placement.clean(self.cfg, apply=True)
            self.assertEqual([kept], placement.worktrees())


class TestClean(unittest.TestCase):
    def setUp(self):
        base = temp_dir(self, resolve=True)
        self.cfg = make_config(base / "Repos", [])
        self.repo = scratch_repo(self.cfg.root / "app", branch="main")
        git(self.repo, "commit", "--allow-empty", "-q", "-m", "x")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.cfg.worktrees.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))  # no real dispatch claim from this device holds a story

    def add(self, name, branch=None, age_hours=3):
        """A worktree from origin/main with no commit. Its folder, its .git file and its index are dated age_hours back, so no
        builder has used it lately (#1045)."""
        path = self.cfg.worktrees / name
        git(self.repo, "worktree", "add", "-q", str(path), "-b", branch or name)
        old = time.time() - age_hours * 3600
        for stamped in (path, path / ".git", self.repo / ".git" / "worktrees" / name / "index"):
            os.utime(stamped, (old, old))
        return path

    def claims(self, claims):
        home = temp_dir(self)
        (home / "dispatch-claims.json").write_text(json.dumps(claims))
        return mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)})

    def test_a_fresh_worktree_and_one_whose_builder_ran_git_lately_are_kept_by_apply(self):
        fresh, active = self.add("fresh", age_hours=0), self.add("active")
        os.utime(self.repo / ".git" / "worktrees" / "active" / "index")  # a git command just rewrote the index, though the folder is old
        near, past = self.add("near", age_hours=1.9), self.add("past", age_hours=2.1)  # either side of the 2-hour window
        lines = placement.clean(self.cfg, apply=True)
        for path in (fresh, active, near):
            self.assertTrue(path.exists())
            self.assertTrue(any(line.startswith(f"KEEP   {path}") and "used in the last" in line for line in lines))
        self.assertFalse(past.exists())

    def test_a_worktree_whose_story_has_a_live_dispatch_claim_is_kept(self):
        path = self.add("story-77", branch="story/77")
        with self.claims({"OliverCode#77": {"agent": "builder", "at": time.time() - 1.9 * 3600}}):
            lines = placement.clean(self.cfg, apply=True)
        self.assertTrue(path.exists())
        self.assertTrue(any("dispatch claim holds story #77" in line for line in lines))

    def test_an_expired_dispatch_claim_does_not_keep_its_worktree(self):
        path = self.add("story-78", branch="story/78")
        with self.claims({"OliverCode#78": {"agent": "builder", "at": time.time() - 2.1 * 3600}}):
            placement.clean(self.cfg, apply=True)
        self.assertFalse(path.exists())

    def test_a_merged_clean_worktree_is_listed_and_kept_without_apply(self):
        path = self.add("done")
        self.assertIn(f"REMOVE {path}", " ".join(placement.clean(self.cfg)))
        self.assertTrue(path.exists())
        # An ignored .env exists nowhere else, so a worktree holding one is kept.
        common = Path(subprocess.run(["git", "-C", str(path), "rev-parse", "--git-common-dir"], capture_output=True, text=True).stdout.strip())
        exclude = (common if common.is_absolute() else path / common) / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(".env\n")
        (path / ".env").write_text("TOKEN=local\n")
        self.assertIn(f"KEEP   {path}", " ".join(placement.clean(self.cfg)))
        self.assertIn(f"KEEP   {path} (uncommitted changes)", " ".join(placement.clean(self.cfg)))

    def test_a_landed_story_is_removed_though_its_commits_are_no_ancestor_and_unlanded_work_stays(self):
        landed, open_ = self.add("story-90", branch="story/90"), self.add("story-91", branch="story/91")
        [git(path, "commit", "--allow-empty", "-q", "-m", "work") for path in (landed, open_)]
        old = time.time() - 3 * 3600  # a commit may rewrite the worktree's index, so the age is set after it
        for path in (landed, open_):
            for stamped in (path, path / ".git", self.repo / ".git" / "worktrees" / path.name / "index"):
                os.utime(stamped, (old, old))
        git(self.repo, "commit", "--allow-empty", "-q", "-m", "Landed (#90)")  # the squash: a new hash, not the branch's
        git(self.repo, "update-ref", "refs/remotes/origin/staging", "HEAD")  # origin/main stays behind: the engine branch is the landing branch
        self.enterContext(mock.patch("lib.agent_loop.default_branch", return_value="staging"))
        self.assertIn(f"REMOVE {landed}", " ".join(placement.clean(self.cfg)))
        self.assertIn(f"KEEP   {open_} (finish or discard story #91: branch story/91 has commits not on origin/staging)", placement.clean(self.cfg))
        self.assertTrue(placement.remove_landed(landed))
        self.assertFalse(landed.exists())
        self.assertFalse(placement.remove_landed(open_ / "missing"))

    def test_a_change_that_landed_under_another_name_counts_as_merged_and_one_that_never_landed_does_not(self):  # #2592
        landed, open_ = self.add("story-92", branch="story/92"), self.add("story-93", branch="story/93")
        (landed / "a.txt").write_text("v2\n")
        git(landed, "add", "a.txt")
        git(landed, "commit", "-q", "-m", "work")  # no (#N): it lands under another name or branch
        (open_ / "b.txt").write_text("unlanded\n")
        git(open_, "add", "b.txt")
        git(open_, "commit", "-q", "-m", "work")
        (self.repo / "a.txt").write_text("v2\n")  # main holds the same final content under a different message
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "-m", "landed elsewhere")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        found = {wt.path.name: wt for wt in placement.worktrees(self.cfg)}
        self.assertTrue(found["story-92"].merged)
        self.assertFalse(found["story-93"].merged)

    def test_the_worktrees_that_hold_the_running_code_or_the_installed_rules_are_kept_whatever_their_state(self):  # #1724
        engine, installed = self.add("engine"), self.add("installed")
        (installed / "CLAUDE.md").write_text("rules\n")  # uncommitted, and the line still names OliverCode
        home = temp_dir(self)
        (home / ".claude").mkdir()
        (home / ".claude" / "CLAUDE.md").symlink_to(installed / "CLAUDE.md")
        with mock.patch.object(placement, "OC_ROOT", engine), mock.patch.dict(os.environ, {"HOME": str(home)}):
            for apply in (False, True):
                lines = placement.clean(self.cfg, apply=apply)
                for path in (engine, installed):
                    self.assertIn(f"KEEP   {path} (OliverCode runs from it)", lines)
        for path in (engine, installed):
            self.assertTrue(path.exists())

    def test_the_daily_tidy_keeps_the_engine_worktree_and_asks_nothing_about_it(self):  # #1724
        path = self.add("engine")
        with mock.patch.object(placement, "OC_ROOT", path), mock.patch.object(placement, "remote_branches", return_value=[]):
            problems = maintain.check_tidy(self.cfg, True, ps_text="", tasks_dir=self.cfg.root / "none")
        self.assertTrue(path.exists())
        self.assertEqual([], problems)

    def test_uncommitted_work_is_kept(self):
        path = self.add("busy")
        (path / "note.txt").write_text("work\n")
        lines = placement.clean(self.cfg, apply=True)
        self.assertTrue(path.exists())
        self.assertTrue(any(line.startswith("KEEP") and "uncommitted" in line for line in lines))

    def test_unmerged_commits_are_kept(self):
        path = self.add("ahead")
        git(path, "commit", "--allow-empty", "-q", "-m", "more work (#656)")
        lines = placement.clean(self.cfg, apply=True)
        self.assertTrue(path.exists())
        self.assertTrue(any(line.startswith("KEEP") and "not on origin/main" in line and "finish or discard story #656" in line for line in lines))


class TestViolation(unittest.TestCase):
    def setUp(self):
        base = temp_dir(self, resolve=True)
        self.cfg = make_config(base / "Repos", [])
        self.cfg.root.mkdir()
        self.cwd = self.cfg.root / "app"

    def check(self, line):
        return placement_gate.violation(shlex.split(line), self.cwd, self.cfg)

    def test_a_worktree_under_the_folder_or_a_clone_into_the_root_and_other_git_pass(self):
        for command in (f"git worktree add {self.cfg.worktrees}/x -b x", f"git clone https://github.com/o/r.git {self.cfg.root}/r",
                        "git worktree list", "git status"):
            with self.subTest(command=command):
                self.assertEqual("", self.check(command))

    def test_a_checkout_outside_its_home_is_refused_and_names_the_right_path(self):
        app, downloads = self.cfg.root / "app", self.cfg.root.parent / "Downloads"
        for folder, command, text in (
                (app, "git worktree add /tmp/x -b x", "_worktrees.noindex/x"),  # the folder name, not the absolute path, keeps the message under 200 characters
                (app, "git worktree add ../app-wt main", "_worktrees.noindex/app-wt"),
                (downloads, "git clone https://github.com/o/r.git", "clone it as r")):
            with self.subTest(command=command):
                self.cwd = folder
                self.assertIn(text, self.check(command))

    def test_a_scratch_file_in_a_guarded_folder_is_refused_and_a_deliverable_or_the_work_folder_is_not(self):  # #2361
        home = self.cfg.root.parent
        with mock.patch.object(Path, "home", return_value=home):
            for command, request, refused in (
                    ("echo x > out-1.txt", "", True), ("cp a.txt a-backup.txt", "", True), ("touch tmp-x", "", True), ("cat a >scratch-b", "", True),
                    (f"echo x > {home}/Documents/notes-copy", "", True), (f"echo x > {self.cfg.worktrees}/out-2", "", True),
                    ("echo x > report.md", "", False), ("echo x > out-1.txt", "save it as out-1.txt", False),
                    (f"echo x > {placement.work_dir()}/out-1.txt", "", False), ("cat out-1.txt", "", False),
                    ("mv out-x.txt ~/.olivercode/work/", "", False)):
                with self.subTest(command=command):
                    self.assertEqual(refused, bool(placement_gate.scratch_violation(shlex.split(command), self.cwd, self.cfg, lambda: request)))
        self.assertIn(".olivercode/work", placement_gate.scratch_violation(["touch", "tmp-x"], self.cwd, self.cfg))


class TestGuardScript(unittest.TestCase):
    def run_guard(self, command, cwd):
        payload = json.dumps({"tool_input": {"command": command}, "cwd": str(cwd)})
        done = subprocess.run([sys.executable, str(GUARD)], input=payload, capture_output=True, text=True)
        return done.returncode, done.stdout

    def test_a_command_that_only_names_git_clone_is_not_a_clone(self):
        for command in ("echo git clone https://github.com/o/r", "grep -n git clone README.md"):
            self.assertEqual((0, ""), self.run_guard(command, "/tmp"), command)


class TestOtherDevice(unittest.TestCase):
    """A repo that belongs to another device stays out of every fleet walk and is refused here (#637)."""

    def setUp(self):
        base = temp_dir(self, resolve=True)
        self.root = base / "Repos"
        self.root.mkdir()
        self.cfg = make_config(self.root, [])
        local = base / "local.json"
        local.write_text(json.dumps({"otherDeviceRepos": ["Work-Assets"], "otherDeviceOwners": ["Work-Org"]}))
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(local)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_clone_by_name_or_owner_is_found_by_health_with_its_fix(self):
        by_name = scratch_repo(self.root / "work-assets")
        by_owner = scratch_repo(self.root / "thing")
        git(by_owner, "remote", "add", "origin", "https://github.com/work-org/thing.git")
        scratch_repo(self.root / "fine")
        found = {f.path.name: f for f in placement.findings(self.cfg) if f.kind == "other-device"}
        self.assertEqual({"work-assets", "thing"}, set(found))
        self.assertIn("move it out of the repo root or remove it", found["thing"].fix)
        self.assertTrue(by_name.exists())

    def test_a_clone_of_another_devices_repo_is_refused(self):
        why = placement_gate.violation(shlex.split(f"git clone https://github.com/work-org/thing.git {self.root}/thing"), self.root, self.cfg)
        self.assertIn("belongs to another device", why)
        self.assertEqual("", placement_gate.violation(shlex.split(f"git clone https://github.com/me/thing.git {self.root}/thing"), self.root, self.cfg))

    def test_no_agent_creates_a_github_repo_for_a_folder_without_an_origin(self):
        bare = self.root / "bare"
        scratch_repo(bare)
        why = placement_gate.repo_create_violation(shlex.split("gh repo create --private --source=. --push"), bare)
        self.assertIn("report the folder to the owner", why)
        self.assertIn("report the folder", placement_gate.repo_create_violation(shlex.split("gh repo create --source ../bare"), self.root / "x"))
        git(bare, "remote", "add", "origin", "https://github.com/me/bare.git")
        self.assertEqual("", placement_gate.repo_create_violation(shlex.split("gh repo create --source=. --push"), bare))
        self.assertEqual("", placement_gate.repo_create_violation(shlex.split("gh repo create newthing --private"), bare))
        self.assertEqual("", placement_gate.repo_create_violation(shlex.split("gh repo view"), bare))
