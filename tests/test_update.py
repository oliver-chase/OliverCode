"""`olivercode update`: the checks before it moves a checkout, the pull or move itself, the install and hook sync after it,
the row it writes, and the per-user settings a release must leave alone."""

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, git as support_git, quiet, scratch_repo, temp_dir, unseal_git

from lib import agent_loop, cmd_install, cmd_repo, local_config, update_state  # noqa: E402

USER_FILES = ("olivercode.local.json", "shared/repo-profiles.local.json", "docs/backlog-config.local.json")


def git(cwd, *args):
    return support_git(cwd, *args).stdout.strip()


def write(root, rel, text):
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


def run_update(clone, install=None):
    """Run `olivercode update` on clone: git runs for real, `install(clone)` runs in-process when given, with the same
    environment a subprocess would inherit from the `env=` kwarg `command_update` passes it, and every other command is
    a no-op. Returns (exit code, output, commands run)."""
    ran, real_run = [], subprocess.run

    def fake_run(argv, **kwargs):
        if argv[0] == "git":
            return real_run(argv, **kwargs)
        if argv[0] != "gh":
            ran.append(argv[-1])
        if install and argv[-1] == "install":
            with mock.patch.dict(os.environ, kwargs.get("env") or {}, clear=False):
                install(clone)
        return mock.Mock(returncode=0, stdout="", stderr="")
    with mock.patch.object(update_state.subprocess, "run", side_effect=fake_run), mock.patch.object(cmd_install, "check_python", return_value=[]):  # no interpreter probe or link write here
        code, out = quiet(update_state.command_update, clone)
    return code, out, ran


class Checkout(unittest.TestCase):
    """An origin with one shipped skill, this device's clone of it, and an isolated home."""

    def setUp(self):
        unseal_git(self)  # a linked worktree's git calls are sealed for the owner's sign-ins (#3686); these tests run git plain (#3693)
        base = temp_dir(self, resolve=True)
        self.origin, self.seed, self.clone = base / "origin.git", base / "seed", base / "checkout"
        scratch_repo(self.origin, bare=True, branch="main")
        scratch_repo(self.seed, branch="main")
        write(self.seed, "skills/shipped/SKILL.md", "shipped v1")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "seed (#661)")
        git(self.seed, "remote", "add", "origin", str(self.origin))
        git(self.seed, "push", "-q", "-u", "origin", "main")
        git(base, "clone", "-q", str(self.origin), str(self.clone))
        scratch_repo(self.clone)  # the identity the tests commit with
        self.home, self.ohome = temp_dir(self, resolve=True), temp_dir(self, resolve=True)
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.home), "OLIVERCODE_HOME": str(self.ohome)}),
                      mock.patch("lib.repo_gates.hook_templates"), mock.patch.object(cmd_install, "_work_folder"),
                      mock.patch("lib.repo_gates.has_gates", return_value=False)):
            self.enterContext(patch)

    def release(self, rel, text):
        """Push a new shipped commit to origin, as a release does."""
        write(self.seed, rel, text)
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "release (#661)")
        git(self.seed, "push", "-q", "origin", "main")

    def install(self):
        return quiet(cmd_install.command_install, self.clone)

    def update(self):
        code, out, calls = run_update(self.clone, cmd_install.command_install)
        return code, calls, out


class ScenarioOneKeepsLocalOverrides(Checkout):
    def test_shipped_files_change_while_the_override_stays(self):
        write(self.ohome / "skills", "shipped/SKILL.md", "local override")
        self.release("skills/shipped/SKILL.md", "shipped v2")

        code, calls, _ = self.update()

        self.assertEqual((code, calls), (0, ["install", "sync-hooks"]))
        self.assertEqual((self.clone / "skills" / "shipped" / "SKILL.md").read_text(), "shipped v2")
        link = self.home / ".claude" / "skills" / "shipped"
        self.assertEqual(link.resolve(), (self.ohome / "skills" / "shipped").resolve())
        self.assertEqual((link / "SKILL.md").read_text(), "local override")
        self.assertEqual(git(self.clone, "status", "--porcelain"), "")

    def test_an_override_only_skill_is_linked_too(self):
        write(self.ohome / "skills", "my-own/SKILL.md", "this device only")
        self.install()
        self.assertEqual((self.home / ".claude" / "skills" / "my-own" / "SKILL.md").read_text(), "this device only")

    def test_a_removed_override_points_the_skill_back_at_the_shipped_copy_in_place(self):
        write(self.ohome / "skills", "shipped/SKILL.md", "local override")
        self.install()
        shutil.rmtree(self.ohome / "skills" / "shipped")
        _, out = self.install()
        link = self.home / ".claude" / "skills" / "shipped"
        self.assertEqual(link.resolve(), (self.clone / "skills" / "shipped").resolve())
        self.assertFalse(any(p.name.endswith("pre-olivercode") for p in (self.home / ".claude" / "skills").iterdir()), out)


class NeverAsksWhichReposToGovern(Checkout):
    """#3315: only `olivercode repos` or `install` run by hand ever ask which repos this machine governs;
    `update` never does, even on a first install run from the owner's own terminal, and a repo that never
    answered stays unmentioned."""

    def test_update_asks_nothing_and_leaves_an_unlisted_repo_unmentioned(self):
        config = self.home / "olivercode.local.json"
        fleet = self.home / "fleet"
        fleet.mkdir()
        config.write_text(json.dumps({"repoRoot": str(fleet)}))
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(config)}), \
                mock.patch.object(cmd_install, "owner_terminal", return_value=True), \
                mock.patch.object(cmd_repo, "_ask_include") as asked, \
                mock.patch.object(cmd_repo, "_ask_repair") as asked_repair:
            code, calls, out = self.update()
        self.assertEqual((code, calls), (0, ["install", "sync-hooks"]), out)
        asked.assert_not_called()
        asked_repair.assert_not_called()
        self.assertEqual(json.loads(config.read_text()), {"repoRoot": str(fleet)}, "no repo question is asked, so no answer is saved")


class ScenarioTwoRefusesADirtyOrDivergedCheckout(Checkout):
    def refused(self, head, out_and_codes):
        """Assert update changed nothing and printed one `Fix:` line; return that line."""
        code, calls, out = out_and_codes
        self.assertEqual((code, calls), (1, []), out)
        self.assertIn("changed nothing", out)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), head)
        fixes = [line for line in out.splitlines() if line.startswith("Fix: git -C ")]
        self.assertEqual(len(fixes), 1, out)
        return fixes[0]

    def test_a_changed_tracked_file_is_refused_and_the_stash_command_is_named(self):
        self.release("skills/shipped/SKILL.md", "shipped v2")
        write(self.clone, "skills/shipped/SKILL.md", "mine")
        fix = self.refused(git(self.clone, "rev-parse", "HEAD"), self.update())
        self.assertIn("stash push", fix)
        self.assertEqual((self.clone / "skills" / "shipped" / "SKILL.md").read_text(), "mine")

    def test_a_rebase_in_progress_is_refused_and_the_abort_command_is_named(self):
        self.release("skills/shipped/SKILL.md", "shipped v2")
        (self.clone / ".git" / "rebase-merge").mkdir()
        self.assertIn("rebase --abort", self.refused(git(self.clone, "rev-parse", "HEAD"), self.update()))

    def test_local_commits_are_refused_with_or_without_a_release_and_the_branch_fix_works(self):
        """A checkout holding commits origin lacks is refused, so none is left on main (#785), and a local commit beside a release is not a rewrite (#1032)."""
        for release in (False, True):
            with self.subTest(release=release):
                git(self.clone, "commit", "-q", "--allow-empty", "-m", "local work (#661)")
                if release:
                    self.release("skills/shipped/SKILL.md", "shipped v2")
                fix = self.refused(git(self.clone, "rev-parse", "HEAD"), self.update())
                self.assertIn("branch olivercode-local", fix)
                self.assertIn("reset --keep origin/main", fix)
                self.assertNotIn("push", fix)
        mine = git(self.clone, "rev-parse", "HEAD")
        subprocess.run(fix[len("Fix: "):], shell=True, check=True, capture_output=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
        self.assertEqual(git(self.clone, "rev-parse", "olivercode-local"), mine)
        code, calls, out = self.update()
        self.assertEqual((code, calls), (0, ["install", "sync-hooks"]), out)

    def test_a_detached_checkout_holding_commits_no_ref_holds_is_refused_and_the_branch_fix_keeps_them(self):
        git(self.clone, "checkout", "-q", "--detach")
        git(self.clone, "commit", "-q", "--allow-empty", "-m", "stranded work (#2981)")
        mine = git(self.clone, "rev-parse", "HEAD")
        fix = self.refused(mine, self.update())
        self.assertIn("branch olivercode-local", fix)
        self.assertNotIn("reset", fix)
        subprocess.run(fix[len("Fix: "):], shell=True, check=True, capture_output=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
        self.assertEqual(git(self.clone, "rev-parse", "olivercode-local"), mine)

    def test_a_rewritten_origin_is_realigned_after_saving_the_old_main_to_a_backup_branch(self):
        """origin holds a replaced copy of the local commit, so update saves the old main and realigns (#1032)."""
        git(self.clone, "commit", "-q", "--allow-empty", "-m", "local work (#661)")
        mine = git(self.clone, "rev-parse", "HEAD")
        write(self.seed, "skills/shipped/SKILL.md", "shipped v2")
        git(self.seed, "commit", "-q", "-am", "local work (#661)")
        git(self.seed, "push", "-q", "origin", "main")
        code, calls, out = self.update()
        self.assertEqual((code, calls), (0, ["install", "sync-hooks"]), out)
        self.assertIn("olivercode-local", out)
        self.assertIn("origin/main", out)
        self.assertEqual(git(self.clone, "rev-parse", "olivercode-local"), mine)


class RewrittenRemote(unittest.TestCase):
    def setUp(self):
        tmp = temp_dir(self)
        self.origin, self.clone = tmp / "origin", tmp / "clone"
        scratch_repo(self.origin, branch="main")
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "base")
        (self.origin / "f").write_text("old")
        git(self.origin, "add", "f")
        git(self.origin, "commit", "-q", "-m", "shared work")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        (self.origin / "f").write_text("rewritten")
        git(self.origin, "commit", "-q", "-a", "--amend", "-m", "shared work")
        git(self.clone, "fetch", "-q")

    def test_a_checkout_only_behind_is_not_rewritten(self):
        git(self.clone, "reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(git(self.clone, "rev-list", "--count", "HEAD..@{u}"), "1")
        self.assertFalse(update_state.rewritten(self.clone))


class StableCheckout(unittest.TestCase):
    """A steady copy checked out at the stable tag, which names no branch (#1611). The setup guide's commands make it."""

    def setUp(self):
        tmp = temp_dir(self)
        self.origin, self.clone = tmp / "origin", tmp / "clone"
        scratch_repo(self.origin, branch="main")
        (self.origin / "VERSION").write_text("1.0.0\n")
        git(self.origin, "add", "VERSION")
        git(self.origin, "commit", "-q", "-m", "release one")
        git(self.origin, "tag", "stable")
        (self.origin / "VERSION").write_text("2.0.0\n")
        git(self.origin, "commit", "-q", "-a", "-m", "release two")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        git(self.clone, "checkout", "-q", "--detach", "refs/tags/stable")

    def move_stable_tag_to_main(self):
        git(self.origin, "tag", "-f", "stable", "main")

    def run_update(self):
        with mock.patch("lib.update_state.rewritten", return_value=False):
            return run_update(self.clone)

    def test_the_tag_moved_checks_out_the_new_commit_runs_install_and_prints_nothing(self):
        self.move_stable_tag_to_main()
        code, out, ran = self.run_update()
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), git(self.origin, "rev-parse", "main"))
        self.assertEqual((code, ran), (0, ["install", "sync-hooks"]))
        self.assertEqual("", out)

    def test_an_unmoved_tag_prints_nothing(self):
        code, out, ran = self.run_update()
        self.assertEqual((code, ran), (0, ["install", "sync-hooks"]))
        self.assertEqual("", out)

    def test_a_local_change_refuses_before_anything_changes_and_its_fix_works(self):
        self.move_stable_tag_to_main()
        head = git(self.clone, "rev-parse", "HEAD")
        (self.clone / "VERSION").write_text("local edit\n")
        code, out, ran = self.run_update()
        self.assertEqual((code, ran, git(self.clone, "rev-parse", "HEAD")), (1, [], head))
        fix = re.search(r"Fix: (.*)", out).group(1)
        subprocess.run(fix, shell=True, check=True, capture_output=True)
        self.assertEqual(git(self.clone, "status", "--porcelain", "--untracked-files=no"), "")


class UpdateRunsInstall(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch("lib.update_state.rewritten", return_value=False))  # never realign the real checkout
        self.enterContext(mock.patch("lib.update_state.detached", return_value=False))  # a branch checkout pulls, never moves to the tag (#1611)
        self.enterContext(mock.patch("lib.gitfiles.out", return_value=""))  # the row's git reads would count as update's own commands (UpdateLeavesARow covers the row)
        self.enterContext(mock.patch.object(agent_loop, "append_run_log"))

    def test_install_and_sync_run_the_launcher_the_pull_updated_and_a_story_makes_the_hook_sync_commit(self):
        argvs = []
        with mock.patch("lib.update_state.problem", return_value=None), \
                mock.patch.object(update_state.subprocess, "run",
                                  side_effect=lambda argv, **kw: argvs.append(argv) or mock.Mock(returncode=0)):
            update_state.command_update(story="848")
        self.assertTrue(all(a[1].endswith("scripts/olivercode") for a in argvs[1:]), argvs)
        sync = next(a for a in argvs if "sync-hooks" in a)
        self.assertEqual(sync[-3:], ["--commit", "--story", "848"])


class UpdateSyncsIncludedRepos(unittest.TestCase):
    setUp = UpdateRunsInstall.setUp

    def run_fleet(self, names, excluded, code_of):
        """command_update over the repos NAMES, every one a hook-sync candidate, each sync's exit code from code_of(argv).
        Returns (exit code, the sync argvs, the (repo, story) pairs closed)."""
        argvs, closed = [], []

        def fake_run(argv, **kw):
            argvs.append(argv)
            return mock.Mock(returncode=code_of(argv))

        with mock.patch("lib.update_state.problem", return_value=None), \
                mock.patch.object(local_config, "setting", side_effect={"repairIncluded": True}.get), \
                mock.patch.object(local_config, "excluded_repos", return_value=list(excluded)), \
                mock.patch.object(local_config, "included_repos", return_value=list(names)), \
                mock.patch.object(update_state.repo_state, "repos_under_root", return_value=[Path(f"/fleet/{n}") for n in names]), \
                mock.patch.object(update_state.repo_gates, "hook_variant", return_value=(False, "", False)), \
                mock.patch.object(update_state.repo_gates, "hooks_differ", return_value=True), \
                mock.patch.object(update_state.gitfiles, "changed_paths", return_value=[]), \
                mock.patch.object(update_state, "_repair_story", side_effect=lambda p: str(11 + names.index(p.name))), \
                mock.patch.object(update_state.gitfiles, "origin_of", side_effect=lambda p: p.name), \
                mock.patch.object(update_state.board_api, "gh_api", side_effect=lambda a: closed.append(tuple(a[2].split("/")[1::2]))), \
                mock.patch.object(update_state.subprocess, "run", side_effect=fake_run):
            code = update_state.command_update()
        return code, argvs, closed

    def test_each_included_repo_gets_its_own_story_and_an_excluded_one_gets_none(self):
        code, argvs, closed = self.run_fleet(("a", "b", "c"), ["c"], lambda argv: 0)
        repo_runs = [a[3:] for a in argvs if len(a) > 3 and a[3].startswith("/fleet/")]
        self.assertEqual([["/fleet/a", "--commit", "--story", "11"], ["/fleet/b", "--commit", "--story", "12"]], repo_runs)
        self.assertEqual([("a", "11"), ("b", "12")], closed)

    def test_a_failed_repo_sync_does_not_stop_the_next_repo_and_its_story_stays_open(self):
        code, argvs, closed = self.run_fleet(("a", "b"), [], lambda argv: 1 if "/fleet/a" in argv else 0)
        self.assertEqual(1, code)
        self.assertTrue(any("/fleet/b" in a for a in argvs))
        self.assertEqual([("b", "12")], closed)

    def test_repair_story_reuses_an_open_story_with_the_same_title_and_files_none(self):
        with mock.patch.object(local_config, "has_backlog_config", return_value=True), \
                mock.patch.object(update_state.board_api, "epic_of", return_value=("o/r", 5, "open")), \
                mock.patch.object(update_state.board_api, "gh_api",
                                  return_value=mock.Mock(returncode=0, stdout=json.dumps([{"number": 7, "title": "Sync the hooks of a"}]))), \
                mock.patch.object(update_state.board_api, "file_story") as filed:
            self.assertEqual("7", update_state._repair_story(Path("/fleet/a")))
        filed.assert_not_called()

    def test_the_repo_sync_argv_is_accepted_and_the_repos_hooks_match_the_template_under_its_story(self):
        base = temp_dir(self, resolve=True)
        fleet = base / "fleet"
        repo = scratch_repo(fleet / "included", branch="main", files={"QUALITY_BASELINE.md": "baseline\n"})  # adopted, so sync-hooks takes it
        config = base / "olivercode.local.json"
        config.write_text(json.dumps({"repoRoot": str(fleet), "repairIncluded": True, "includedRepos": ["included"]}))
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(base / "home"), "OLIVERCODE_LOCAL_CONFIG": str(config), "OLIVERCODE_HOME": str(base / "ochome"), "OLIVERCODE_ARCHIVED": "off"}))
        real_run = subprocess.run

        def fake_run(argv, **kwargs):
            if argv[0] == "git" and "pull" in argv:  # OliverCode's own checkout is never pulled here
                return mock.Mock(returncode=0)
            if argv[0] == "git" or (str(repo) in argv and "sync-hooks" in argv):  # the included repo's git and its sync run for real
                return real_run(argv, **kwargs)
            return mock.Mock(returncode=0)  # install and the walk over OliverCode's own repos are not under test here
        with mock.patch.object(update_state.subprocess, "run", side_effect=fake_run), \
                mock.patch("lib.update_state.problem", return_value=None), \
                mock.patch.object(update_state, "_repair_story", return_value="5"), \
                mock.patch.object(update_state.board_api, "gh_api"):
            code = update_state.command_update(story=None)
        self.assertEqual(0, code)
        self.assertEqual((repo / ".githooks" / "pre-commit").read_bytes(), (REPO_ROOT / "core" / "templates" / "project" / "pre-commit").read_bytes())
        self.assertIn("#5", git(repo, "log", "-1", "--format=%B"))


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
        self.assertEqual({"v", "commit", "check", "code", "before", "after", "at"} | ({"step"} if step else set()), set(row))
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

    def run_stubbed(self, codes: dict) -> tuple[int, list[str]]:
        """update with git run for real and each named command, `pull`, `install` or `sync-hooks`, ending with its code or raising it.
        Returns the exit code and the named commands run, in order."""
        real_run, ran = update_state.subprocess.run, []

        def fake_run(argv, **kwargs):
            name = "pull" if "pull" in argv else argv[2] if argv[0] != "git" else ""
            if not name:
                return real_run(argv, **kwargs)
            ran.append(name)
            result = codes.get(name, 0)
            if isinstance(result, BaseException):
                raise result
            return mock.Mock(returncode=result)
        with mock.patch.object(update_state.subprocess, "run", side_effect=fake_run):
            code, self.said = quiet(update_state.command_update, self.clone)
        return code, ran

    def test_a_pull_is_followed_by_install_hook_sync_in_new_processes(self):
        for codes, expected in (({"pull": 1}, (1, ["pull"])),
                                ({"install": 1}, (1, ["pull", "install", "sync-hooks"]))):
            with self.subTest(codes=codes):
                self.assertEqual(self.run_stubbed(codes), expected)
        self.run_stubbed({"pull": 1})
        self.assertIn("pull --ff-only\n", self.said.split("Fix: git -C ")[1])

    def test_a_realign_git_refuses_prints_the_commands_that_finish_it(self):
        with mock.patch("lib.update_state.rewritten", return_value=True), \
                mock.patch("lib.update_state.realign", return_value=None):
            code, said = quiet(update_state.command_update, self.clone)
        self.assertEqual(1, code)
        self.assertIn(" reset --keep ", said.split("Fix: git -C ")[1])

    def test_each_later_failure_names_its_step_and_the_first_one_wins(self):
        head = self.head()
        for codes, code, step in (({"pull": 128}, 128, "pull"), ({"install": 1}, 1, "install"), ({"sync-hooks": 2}, 2, "sync-hooks"),
                                  ({"install": 1, "sync-hooks": 2}, 1, "install")):
            (self.ohome / "run-log.jsonl").unlink(missing_ok=True)
            self.assertEqual(code, self.run_stubbed(codes)[0])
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


class WithIgnore(Checkout):
    """The checkout ships OliverCode's own .gitignore, and this device's settings file sits at its root."""

    def setUp(self):
        super().setUp()
        self.release(".gitignore", (REPO_ROOT / ".gitignore").read_text())
        git(self.clone, "pull", "-q", "--ff-only")
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(self.clone / "olivercode.local.json"), "OLIVERCODE_GH_PROBE": "0"})
        patch.start()
        self.addCleanup(patch.stop)


class SettingsHaveOnePerUserHome(WithIgnore):
    def test_every_per_user_file_is_git_ignored_in_this_checkout(self):
        for rel in USER_FILES:
            ignored = subprocess.run(["git", "-C", str(self.clone), "check-ignore", "-q", "--no-index", rel])
            self.assertEqual(ignored.returncode, 0, f"{rel} is not git-ignored")

    def test_no_per_user_file_is_tracked_at_the_repo_root(self):
        tracked = set(git(REPO_ROOT, "ls-files").splitlines())
        self.assertEqual(sorted(set(USER_FILES) & tracked), [])


class UntrackedFilesDoNotBlockTheUpdate(WithIgnore):
    def test_an_untracked_note_lets_the_update_run(self):
        write(self.clone, "olivercode.local.json", '{"timeZone": "Europe/London"}')
        write(self.clone, "notes.txt", "mine")
        self.release("skills/shipped/SKILL.md", "shipped v2")
        code, calls, out = self.update()
        self.assertEqual((code, calls), (0, ["install", "sync-hooks"]), out)
        self.assertEqual((self.clone / "skills" / "shipped" / "SKILL.md").read_text(), "shipped v2")
        self.assertEqual((self.clone / "notes.txt").read_text(), "mine")
        settings = json.loads((self.clone / "olivercode.local.json").read_text())
        self.assertEqual(settings, {"timeZone": "Europe/London"})

    def test_an_untracked_file_the_release_adds_is_refused_with_a_stash_of_that_file_only(self):
        write(self.clone, "skills/new/SKILL.md", "mine")
        self.release("skills/new/SKILL.md", "shipped")
        code, calls, out = self.update()
        self.assertEqual((code, calls), (1, []), out)
        self.assertIn("-- skills/new/SKILL.md", out)
        self.assertEqual((self.clone / "skills" / "new" / "SKILL.md").read_text(), "mine")


class AReleaseAddsADefault(unittest.TestCase):
    def test_the_saved_value_wins_and_only_a_missing_key_takes_the_default(self):
        cfg = temp_dir(self) / "local.json"
        cfg.write_text('{"someSetting": true}')
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(cfg)}), \
                mock.patch.dict(local_config.DEFAULTS, {"someSetting": False, "aNewSetting": 5}):
            self.assertIs(local_config.setting("someSetting"), True)
            self.assertEqual(local_config.setting("aNewSetting"), 5)
        self.assertEqual(json.loads(cfg.read_text()), {"someSetting": True})


class TrackedConfigIsNotUserConfig(unittest.TestCase):
    def test_the_local_backlog_config_overrides_the_tracked_one_key_by_key(self):
        repo = temp_dir(self)
        write(repo, "docs/backlog-config.json", json.dumps({"repoOwner": "up", "repoName": "OliverCode",
                                                            "fields": {"status": {"id": "S1"}, "size": {"id": "Z1"}}}))
        self.assertEqual(local_config.backlog_config(repo)["repoOwner"], "up")
        write(repo, "docs/backlog-config.local.json", json.dumps({"repoOwner": "me", "fields": {"status": {"id": "S2"}}}))
        cfg = local_config.backlog_config(repo)
        self.assertEqual((cfg["repoOwner"], cfg["repoName"]), ("me", "OliverCode"))
        self.assertEqual(cfg["fields"], {"status": {"id": "S2"}, "size": {"id": "Z1"}})
        (repo / "docs" / "backlog-config.json").unlink()
        self.assertEqual(local_config.backlog_config(repo)["repoOwner"], "me")

    def test_the_shared_backlog_example_keeps_the_placeholder_owner(self):
        backlog = json.loads((REPO_ROOT / "shared" / "backlog-config.example.json").read_text())
        self.assertEqual(backlog["repoOwner"], "your-github-org-or-user")
