"""Install asks nothing and makes no fleet repo (#993, #1282), and it closes the owner items the removed fleet-sync queued (#1286)."""

import io
import json
import os
import plistlib
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, git, load_script, quiet, run_hook, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import claude_settings, cmd_install, cmd_owner, health_checks  # noqa: E402

IDENTITY = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}


class BoardStep(unittest.TestCase):
    """Install gives each registered repo its board once gh is ready, and stops before any board when it is not (#994)."""

    def gh(self, code, scopes="'project', 'repo'"):
        stderr = f"Token scopes: {scopes}" if code == 0 else "not logged in"
        return mock.patch.object(health_checks, "_gh_auth_status", return_value=subprocess.CompletedProcess(["gh"], code, "", stderr))

    def test_a_signed_out_gh_stops_the_board_step_before_any_repo(self):
        repo = temp_dir(self) / "widget"
        repo.mkdir()
        with self.gh(1), mock.patch("lib.cmd_fleet.command_backlog_setup") as setup:
            problem, out = quiet(cmd_install.board_step, [("widget", repo)])
        setup.assert_not_called()
        self.assertIn("gh auth login", problem)
        self.assertIn("gh auth login", out)

    def test_each_repo_without_a_config_gets_its_board_and_a_valid_one_is_left(self):
        root = temp_dir(self)
        widget, gadget = root / "widget", root / "gadget"
        for repo in (widget, gadget):
            repo.mkdir()
        (widget / "CLAUDE.md").write_text("# widget\n")
        valid = {"repoOwner": "me", "repoName": "gadget", "projectOwner": "me", "projectNumber": 3, "projectId": "PVT_x"}
        applied = []
        loaded = lambda path: valid if "gadget" in str(path) or applied else None  # noqa: E731
        with self.gh(0), mock.patch("lib.backlog_setup.load_config", side_effect=loaded), \
                mock.patch("lib.cmd_fleet.command_backlog_setup", side_effect=lambda argv: applied.append(argv) or 0) as setup:
            problem, out = quiet(cmd_install.board_step, [("widget", widget), ("gadget", gadget)])
        self.assertEqual("", problem)
        setup.assert_called_once_with([str(widget), "--apply"])
        self.assertIn("backlog-config.json", (widget / "CLAUDE.md").read_text())
        self.assertIn("projects/3", out)

    def test_a_config_naming_another_owners_repo_is_treated_as_absent_and_set_up(self):
        repo = temp_dir(self) / "widget"
        (repo / "docs").mkdir(parents=True)
        (repo / "CLAUDE.md").write_text("# widget\n")
        theirs = {"repoOwner": "someone", "repoName": "widget", "projectOwner": "someone", "projectNumber": 3, "projectId": "PVT_x"}
        (repo / "docs" / "backlog-config.json").write_text(json.dumps(theirs))
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/me/widget.git"], check=True)
        with self.gh(0), mock.patch("lib.cmd_fleet.command_backlog_setup", return_value=0) as setup:
            problem, _ = quiet(cmd_install.board_step, [("widget", repo)])
        self.assertEqual("", problem)
        setup.assert_called_once_with([str(repo), "--apply"])

    def test_a_config_naming_this_repo_is_left_alone(self):
        repo = temp_dir(self) / "widget"
        (repo / "docs").mkdir(parents=True)
        mine = {"repoOwner": "me", "repoName": "widget", "projectOwner": "me", "projectNumber": 3, "projectId": "PVT_x"}
        (repo / "docs" / "backlog-config.json").write_text(json.dumps(mine))
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:me/widget.git"], check=True)
        with self.gh(0), mock.patch("lib.cmd_fleet.command_backlog_setup") as setup:
            quiet(cmd_install.board_step, [("widget", repo)])
        setup.assert_not_called()


class RetiredFleetSync(unittest.TestCase):
    """Install closes the owner items the removed fleet-sync command queued and leaves every other item open (#1286)."""

    def test_only_the_open_fleet_sync_items_are_closed_with_the_reason(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            mine = cmd_owner.add("fleet-sync", "alpha is behind", command="git pull", error="diverged")
            other = cmd_owner.add("conform", "beta needs you", command="x", error="y")
            self.assertEqual([mine["id"]], quiet(cmd_install.close_fleet_sync_items)[0])
            by_id = {i["id"]: i for i in cmd_owner.items()}
            self.assertEqual(("done", "open"), (by_id[mine["id"]]["status"], by_id[other["id"]]["status"]))
            self.assertIn("fleet-sync was removed", by_id[mine["id"]]["reason"])
            self.assertEqual([], quiet(cmd_install.close_fleet_sync_items)[0])


class WhoBuilds(unittest.TestCase):
    """The install text and the guide name the commands that build a board story (#1013)."""

    def test_the_first_steps_end_on_building_a_story_in_install(self):
        self.assertIn("1. Set up your repos: say \"set up OliverCode\" in Claude Code", cmd_install.INTRODUCTION)
        self.assertIn("4. File your first story: say what you want in Claude Code, then build it with `olivercode dispatch N` or `olivercode drain REPO`", cmd_install.INTRODUCTION)
        # The approved archive copy has no first-story line; its How it works steps name dispatch and drain instead.
        from lib import cmd_guide
        _, out = quiet(cmd_guide.command_guide, REPO_ROOT)
        self.assertIn("olivercode dispatch 42", out)
        self.assertIn("olivercode drain REPO", out)




class DesignFile(unittest.TestCase):
    """The guide names the design file, and a repo that follows it passes health (#995)."""

    def setUp(self):
        self.config = temp_dir(self) / "olivercode.local.json"
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(self.config)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_repo_following_the_users_design_file_passes_and_one_matching_neither_fails(self):
        root = temp_dir(self)
        oc = root / "oc"
        (oc / "docs").mkdir(parents=True)
        (oc / "docs" / "VOICE.md").write_text("voice\n")
        (oc / "docs" / "DESIGN.md").write_text("shipped\n")
        own = root / "mine.md"
        own.write_text("mine\nown rules\n")
        suite = root / "suite"
        (suite / "docs").mkdir(parents=True)
        (suite / "docs" / "VOICE.md").write_text("voice\nsuite\n")
        (suite / "docs" / "DESIGN.md").write_text("mine\nown rules\nmore\n")
        (suite / "skills" / "x").mkdir(parents=True)
        (suite / "skills" / "x" / "SKILL.md").write_text("x\n")
        skills = root / "claude-skills"
        skills.mkdir()
        (skills / "x").symlink_to(suite / "skills" / "x")
        with mock.patch.dict(os.environ, {"OLIVERCODE_DESIGN_FILE": str(own)}):
            _, out = quiet(health_checks._check_voice_copies, oc, skills)
            self.assertIn("DESIGN.md keeps the shared text", out)
            (suite / "docs" / "DESIGN.md").write_text("other\n")
            _, out = quiet(health_checks._check_voice_copies, oc, skills)
            self.assertIn("DESIGN.md changes the shared text", out)





class InstallAsksNothing(unittest.TestCase):
    """Install reads no input, links the design file the config names, makes no fleet repo and copies the settings of the checkout installed before (#1282)."""

    def setUp(self):
        root = temp_dir(self)
        self.claude = root / ".claude"
        self.config = root / "olivercode.local.json"
        self.prior = root / "prior"
        self.prior.mkdir()
        (self.prior / "CLAUDE.md").write_text("prior rules\n")
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(self.config)})
        patch.start()
        self.addCleanup(patch.stop)
        self.root = root

    def install(self, terminal: bool = True) -> str:
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "owner_terminal", return_value=terminal), \
                mock.patch.object(cmd_install, "_schedule_jobs"), mock.patch.object(cmd_install, "_queue_shim"), \
                mock.patch.object(cmd_install, "board_step") as self.board, mock.patch.object(cmd_install, "_inherit_memory"), \
                mock.patch("builtins.input", side_effect=AssertionError("install read input")), \
                mock.patch("sys.stdin", io.StringIO("")):
            _, out = quiet(cmd_install.command_install, REPO_ROOT)
        return out

    def test_a_user_install_gives_the_checkout_no_board_and_names_the_board_line_for_their_repos(self):
        out = self.install()
        self.board.assert_not_called()
        self.assertIn('"set up OliverCode" in Claude Code, or `olivercode backlog-setup DIR --apply`', out)

    def test_a_maintainer_install_in_the_owner_terminal_runs_the_board_step_for_the_checkout(self):
        self.config.write_text(json.dumps({"engineBranch": "staging"}))
        self.install()
        self.board.assert_called_once_with([("OliverCode", cmd_install.OC_ROOT)])

    def test_install_from_a_session_or_a_pipe_names_each_step_only_the_owner_can_take(self):
        out = self.install(terminal=False)
        for step in ("gh auth login", "gh auth refresh -s project", "Claude Code", "git config --global user.name", "git config --global user.email"):
            self.assertIn(step, out)
        self.assertNotIn("GAP", out)

    def test_install_with_a_terminal_and_empty_stdin_finishes_and_links_the_shipped_design(self):
        out = self.install()
        self.assertEqual((REPO_ROOT / "docs" / "DESIGN.md").resolve(), (self.claude / "DESIGN.md").resolve())
        self.assertNotIn("designAsked", self.config.read_text() if self.config.is_file() else "")
        self.assertNotIn("Path to your own design file", out)
        self.assertNotIn("Ask the user once", out)
        self.assertNotIn("autoStartNextChat", out)
        self.assertNotIn("New in this OliverCode", out)  # a first install names nothing as new (#1825)

    def test_a_record_from_a_release_with_no_names_lists_each_mode_and_each_skill_it_did_not_link(self):
        skills = list(cmd_install.shipped_features(REPO_ROOT)["skills"])
        self.claude.mkdir(parents=True)
        (self.claude / cmd_install.INSTALL_RECORD).write_text(json.dumps({"links": {f"skills/{skills[0]}": "x"}}))
        out = self.install()
        self.assertIn("New in this OliverCode", out)
        self.assertIn("    heads down: ", out)
        self.assertIn(f"    {skills[1]}: ", out)
        self.assertNotIn(f"    {skills[0]}: ", out)
        self.assertNotIn("  Commands\n", out)
        self.assertIn("olivercode guide tour", out)

    def test_a_later_update_names_only_what_the_record_lacks_and_a_repeat_names_nothing(self):
        self.install()
        path = self.claude / cmd_install.INSTALL_RECORD
        record = json.loads(path.read_text())
        skill = next(iter(record["shipped"]["skills"]))
        record["shipped"]["commands"].remove("status")
        record["shipped"]["skills"].remove(skill)
        record["shipped"]["modes"].remove("ask")
        path.write_text(json.dumps(record))
        out = self.install()
        self.assertIn("    status: ", out)
        self.assertIn(f"    {skill}: ", out)
        self.assertIn("    ask: ", out)
        self.assertNotIn("    heads down: ", out)
        self.assertNotIn("New in this OliverCode", self.install())

    def test_a_design_file_in_the_config_is_linked_and_a_leftover_designAsked_is_tolerated(self):
        own = self.root / "mine.md"
        own.write_text("mine\n")
        self.config.write_text(json.dumps({"designFile": str(own), "designAsked": True}))
        self.install()
        self.assertEqual(own.resolve(), (self.claude / "DESIGN.md").resolve())

    def test_install_makes_no_fleet_repo_and_writes_no_fleet_registry(self):
        beside = REPO_ROOT.parent / "fleet-beside"
        existed = beside.exists()
        out = self.install()
        self.assertEqual(existed, beside.exists())
        self.assertNotIn("Fleet repo", out)
        self.assertNotIn("fleetRegistry", self.config.read_text() if self.config.is_file() else "")

    def test_a_second_checkout_copies_the_settings_of_the_one_the_claude_link_names(self):
        self.claude.mkdir()
        (self.claude / "CLAUDE.md").symlink_to(self.prior / "CLAUDE.md")
        (self.prior / "olivercode.local.json").write_text('{"maxBuilders": 3}')
        out = self.install()
        self.assertEqual({"maxBuilders": 3}, json.loads(self.config.read_text()))
        self.assertEqual(1, out.count("[COPIED]"))
        self.assertEqual((REPO_ROOT / "CLAUDE.md").resolve(), (self.claude / "CLAUDE.md").resolve())

    def test_an_existing_settings_file_is_never_overwritten(self):
        self.claude.mkdir()
        (self.claude / "CLAUDE.md").symlink_to(self.prior / "CLAUDE.md")
        (self.prior / "olivercode.local.json").write_text('{"maxBuilders": 3}')
        self.config.write_text('{"maxBuilders": 1}')
        out = self.install()
        self.assertEqual({"maxBuilders": 1}, json.loads(self.config.read_text()))
        self.assertNotIn("[COPIED]", out)

    def test_nothing_is_copied_when_the_link_names_this_checkout_or_the_other_has_no_settings(self):
        self.claude.mkdir()
        (self.claude / "CLAUDE.md").symlink_to(self.prior / "CLAUDE.md")
        self.assertNotIn("[COPIED]", self.install())
        self.assertFalse(self.config.is_file())


class MemoryFollowsCheckout(unittest.TestCase):
    """Activating a checkout links its memory and state folders to the active checkout's, keeping one copy (#1554)."""

    def setUp(self):
        root = temp_dir(self)
        self.claude = root / ".claude"
        self.claude.mkdir()
        self.prior = root / "main"
        self.oc = root / "worktree"
        self.prior.mkdir()
        self.oc.mkdir()
        (self.prior / "CLAUDE.md").write_text("prior rules\n")
        (self.claude / "CLAUDE.md").symlink_to(self.prior / "CLAUDE.md")

    def test_a_checkout_without_the_folders_links_to_the_active_ones_and_copies_nothing(self):
        (self.prior / ".claude-optimization" / "memory").mkdir(parents=True)
        (self.prior / ".claude-optimization" / "memory" / "MEMORY.md").write_text("owner facts\n")
        (self.prior / "state").mkdir()
        (self.prior / "state" / "current_state.md").write_text("handoff\n")
        cmd_install._inherit_memory(self.oc, self.claude)
        memory = self.oc / ".claude-optimization" / "memory"
        self.assertTrue(memory.is_symlink())
        self.assertTrue((self.oc / "state").is_symlink())
        self.assertEqual("owner facts\n", (memory / "MEMORY.md").read_text())
        self.assertEqual("handoff\n", (self.oc / "state" / "current_state.md").read_text())
        self.assertEqual(os.path.realpath(self.prior / ".claude-optimization" / "memory"), os.path.realpath(memory))
        self.assertEqual(["MEMORY.md"], os.listdir(self.prior / ".claude-optimization" / "memory"))

    def test_a_checkout_with_its_own_memory_folder_keeps_it(self):
        (self.prior / ".claude-optimization" / "memory").mkdir(parents=True)
        (self.prior / ".claude-optimization" / "memory" / "MEMORY.md").write_text("theirs\n")
        mine = self.oc / ".claude-optimization" / "memory"
        mine.mkdir(parents=True)
        (mine / "MEMORY.md").write_text("mine\n")
        cmd_install._inherit_memory(self.oc, self.claude)
        self.assertFalse(mine.is_symlink())
        self.assertEqual("mine\n", (mine / "MEMORY.md").read_text())

    def test_a_first_install_with_no_prior_checkout_links_nothing(self):
        cmd_install._inherit_memory(self.oc, self.claude)
        self.assertFalse((self.oc / ".claude-optimization" / "memory").exists())
        self.assertFalse((self.oc / "state").exists())


class MemoryFromMainCheckout(unittest.TestCase):
    """An active worktree with no memory folder links to the main checkout's, and health names the gap until install links it (#1575)."""

    def setUp(self):
        root = temp_dir(self)
        self.claude = root / ".claude"
        self.claude.mkdir()
        self.main = root / "main"
        self.main.mkdir()
        git(self.main, "init", "-q")
        git(self.main, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "init")
        self.wt = root / "worktree"
        git(self.main, "worktree", "add", "-q", "-b", "story-1575", str(self.wt))
        (self.wt / "CLAUDE.md").write_text("rules\n")
        (self.claude / "CLAUDE.md").symlink_to(self.wt / "CLAUDE.md")
        (self.main / ".claude-optimization" / "memory").mkdir(parents=True)
        (self.main / ".claude-optimization" / "memory" / "USER.md").write_text("owner facts\n")
        (self.main / "state").mkdir()
        (self.main / "state" / "current_state.md").write_text("handoff\n")

    def test_an_active_worktree_with_no_folder_links_to_the_main_checkouts_and_copies_nothing(self):
        cmd_install._inherit_memory(self.wt, self.claude)
        memory = self.wt / ".claude-optimization" / "memory"
        self.assertTrue(memory.is_symlink())
        self.assertTrue((self.wt / "state").is_symlink())
        self.assertEqual(os.path.realpath(self.main / ".claude-optimization" / "memory"), os.path.realpath(memory))
        self.assertEqual(["USER.md"], os.listdir(self.main / ".claude-optimization" / "memory"))
        self.assertEqual(["current_state.md"], os.listdir(self.main / "state"))

    def test_the_links_leave_the_worktree_clean(self):
        (self.wt / ".gitignore").write_text((REPO_ROOT / ".gitignore").read_text(encoding="utf-8"), encoding="utf-8")
        cmd_install._inherit_memory(self.wt, self.claude)
        status = git(self.wt, "status", "--porcelain").stdout
        self.assertNotIn(".claude-optimization", status)
        self.assertNotIn("state", status)

    def test_health_names_the_gap_and_the_command_until_install_links_it(self):
        _, out = quiet(health_checks._check_memory_link, self.wt)
        self.assertIn("[WARN]", out)
        self.assertIn("`olivercode install`", out)
        cmd_install._inherit_memory(self.wt, self.claude)
        result, out = quiet(health_checks._check_memory_link, self.wt)
        self.assertEqual((1, 0, 0), result)
        self.assertNotIn("[WARN]", out)

    def test_a_worktree_with_its_own_memory_folder_keeps_it(self):
        mine = self.wt / ".claude-optimization" / "memory"
        mine.mkdir(parents=True)
        (mine / "USER.md").write_text("mine\n")
        cmd_install._inherit_memory(self.wt, self.claude)
        self.assertFalse(mine.is_symlink())
        self.assertEqual("mine\n", (mine / "USER.md").read_text())


class AutoMemoryOff(unittest.TestCase):
    """Install sets Claude Code's autoMemoryEnabled false where the checkout keeps the memory sessions read, says so, leaves a value
    the owner set, and holds it back while auto memory already sits under ~/.claude/projects (#1686)."""

    def setUp(self):
        root = temp_dir(self, resolve=True)
        self.claude = root / ".claude"
        self.claude.mkdir()
        self.settings = self.claude / "settings.json"
        self.projects = self.claude / "projects"
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(root / "oc-home"), "OLIVERCODE_LOCAL_CONFIG": str(root / "local.json")})
        patch.start()
        self.addCleanup(patch.stop)

    def install(self, keeps: bool) -> str:
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "owner_terminal", return_value=True), \
                mock.patch.object(cmd_install, "_schedule_jobs"), mock.patch.object(cmd_install, "_queue_shim"), \
                mock.patch.object(cmd_install, "board_step"), mock.patch.object(cmd_install, "_inherit_memory"), \
                mock.patch.object(cmd_install, "_inherit_local_config"), \
                mock.patch.object(claude_settings, "keeps_memory", return_value=keeps), \
                mock.patch("sys.stdin", io.StringIO("")):
            _, out = quiet(cmd_install.command_install, REPO_ROOT)
        return out

    def settings_now(self) -> dict:
        return json.loads(self.settings.read_text())

    def test_a_checkout_that_keeps_the_memory_sets_it_false_says_so_and_records_it(self):
        out = self.install(keeps=True)
        self.assertIs(False, self.settings_now()[claude_settings.AUTO_MEMORY])
        self.assertIn("[SET] autoMemoryEnabled false in ~/.claude/settings.json", out)
        self.assertIn('"autoMemoryEnabled": true', out)
        self.assertTrue(cmd_install._auto_memory_added())

    def test_a_clone_with_no_memory_folder_gets_no_setting_and_no_line(self):
        out = self.install(keeps=False)
        self.assertNotIn(claude_settings.AUTO_MEMORY, self.settings_now())
        self.assertNotIn("autoMemoryEnabled", out)
        self.assertFalse(cmd_install._auto_memory_added())

    def test_a_value_the_owner_set_stays_and_install_says_so(self):
        for value in (True, False):
            self.settings.write_text(json.dumps({claude_settings.AUTO_MEMORY: value}))
            out = self.install(keeps=True)
            self.assertIs(value, self.settings_now()[claude_settings.AUTO_MEMORY])
            self.assertIn(f"[KEPT] autoMemoryEnabled in ~/.claude/settings.json is {json.dumps(value)}", out)
            self.assertFalse(cmd_install._auto_memory_added())

    def test_auto_memory_already_written_holds_the_setting_back_and_install_counts_the_folders(self):
        (self.projects / "a" / "memory").mkdir(parents=True)
        (self.projects / "a" / "memory" / "MEMORY.md").write_text("x\n")
        (self.projects / "b" / "memory").mkdir(parents=True)
        (self.projects / "b" / "memory" / "notes.md").write_text("y\n")
        (self.projects / "c" / "memory").mkdir(parents=True)  # empty, so it holds no file and is not counted
        out = self.install(keeps=True)
        self.assertNotIn(claude_settings.AUTO_MEMORY, self.settings_now())
        self.assertIn("[HELD] autoMemoryEnabled not set in ~/.claude/settings.json: 2 folder(s) under ~/.claude/projects", out)
        self.assertFalse(cmd_install._auto_memory_added())

    def test_uninstall_takes_out_only_the_setting_install_added(self):
        kept = {"model": "opus", "autoCompactWindow": 400000}  # a window already set, so install adds none (#1749)
        self.settings.write_text(json.dumps(kept))
        self.install(keeps=True)
        self.assertEqual("removed", claude_settings.remove(self.settings, auto_memory=cmd_install._auto_memory_added()))
        self.assertEqual(kept, self.settings_now())


class AutoCompactWindow(unittest.TestCase):
    """Install sets Claude Code's autoCompactWindow where nothing sets one or turns auto-compaction off, records it, and uninstall
    takes out only the value it set (#1749)."""

    def setUp(self):
        root = temp_dir(self, resolve=True)
        self.claude = root / ".claude"
        self.claude.mkdir()
        self.settings = self.claude / "settings.json"
        clean = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")}
        patches = (mock.patch.dict(os.environ, {**clean, "OLIVERCODE_HOME": str(root / "oc-home"), "OLIVERCODE_LOCAL_CONFIG": str(root / "local.json")}, clear=True),
                   mock.patch.object(health_checks, "MANAGED_SETTINGS", root / "managed.json"))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def install(self) -> str:
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "owner_terminal", return_value=False), \
                mock.patch.object(cmd_install, "_schedule_jobs"), mock.patch.object(cmd_install, "_queue_shim"), \
                mock.patch.object(cmd_install, "board_step"), mock.patch.object(cmd_install, "_inherit_memory"), \
                mock.patch.object(cmd_install, "_inherit_local_config"), \
                mock.patch.object(claude_settings, "keeps_memory", return_value=False):
            _, out = quiet(cmd_install.command_install, REPO_ROOT)
        return out

    def uninstall(self) -> None:
        quiet(cmd_install._remove_auto_compact, self.settings)

    def settings_now(self) -> dict:
        return json.loads(self.settings.read_text())

    def test_install_sets_the_window_says_how_to_change_it_and_records_it(self):
        out = self.install()
        self.assertEqual(283000, self.settings_now()["autoCompactWindow"])
        self.assertIn("[SET] autoCompactWindow 283000", out)
        self.assertIn("near 250,000 tokens", out)
        self.assertIn("To change it", out)
        record = health_checks.auto_compact_record()
        self.assertEqual(283000, record["window"])
        out = self.install()
        self.assertNotIn("[SET] autoCompactWindow", out)
        self.assertEqual(283000, self.settings_now()["autoCompactWindow"])
        self.assertEqual(record, health_checks.auto_compact_record())

    def test_install_moves_the_window_it_set_earlier_and_records_the_new_one(self):
        self.settings.write_text(json.dumps({"model": "opus", "autoCompactWindow": 183000}))
        home = Path(os.environ["OLIVERCODE_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home / health_checks.AUTO_COMPACT_RECORD).write_text(json.dumps({"window": 183000, "at": 1_700_000_000}))
        out = self.install()
        self.assertEqual(283000, self.settings_now()["autoCompactWindow"])
        self.assertEqual("opus", self.settings_now()["model"])
        self.assertIn("[SET] autoCompactWindow 283000 in ~/.claude/settings.json, replacing 183000 that install set earlier", out)
        record = health_checks.auto_compact_record()
        self.assertEqual(283000, record["window"])
        self.assertGreater(record["at"], 1_700_000_000)
        self.uninstall()
        self.assertNotIn("autoCompactWindow", self.settings_now())
        self.assertEqual("opus", self.settings_now()["model"])

    def test_a_window_changed_since_install_set_it_stays_and_the_record_does_not_move(self):
        self.install()
        record = health_checks.auto_compact_record()
        self.settings.write_text(json.dumps({**self.settings_now(), "autoCompactWindow": 400000}))
        out = self.install()
        self.assertIn("[KEPT] auto-compaction is already set (autoCompactWindow 400000), so install leaves it", out)
        self.assertEqual(400000, self.settings_now()["autoCompactWindow"])
        self.assertEqual(record, health_checks.auto_compact_record())

    def test_a_lower_window_install_has_no_record_of_stays_and_its_kept_line_names_the_fix(self):
        self.settings.write_text(json.dumps({"autoCompactWindow": 200000}))
        out = self.install()
        self.assertEqual(200000, self.settings_now()["autoCompactWindow"])
        self.assertEqual({}, health_checks.auto_compact_record())
        self.assertIn("[KEPT] autoCompactWindow 200000 in ~/.claude/settings.json is below the 283000 that install sets", out)
        self.assertIn("delete the autoCompactWindow line from ~/.claude/settings.json, then run olivercode install", out)

    def test_each_choice_already_made_stays_and_one_line_names_it(self):
        cases = (({"autoCompactWindow": 500000}, "autoCompactWindow 500000"),
                 ({"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": "auto"}}}, 'modelSettings.claude-opus-5-5.autoCompactWindow "auto"'),
                 ({"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}}, "CLAUDE_CODE_AUTO_COMPACT_WINDOW"),
                 ({"env": {"DISABLE_AUTO_COMPACT": "1"}}, "DISABLE_AUTO_COMPACT"),
                 ({"autoCompactEnabled": False}, "autoCompactEnabled false"))
        for chosen, named in cases:
            self.settings.write_text(json.dumps(chosen))
            out = self.install()
            self.assertEqual([f"  [KEPT] auto-compaction is already set ({named}), so install leaves it"],
                             [line for line in out.splitlines() if "auto-compaction" in line])
            after = self.settings_now()
            self.assertEqual(chosen, {k: after[k] for k in chosen})
            self.assertEqual(chosen.get("autoCompactWindow"), after.get("autoCompactWindow"))
            self.assertEqual({}, health_checks.auto_compact_record())

    def test_the_environment_and_the_old_global_switch_count_as_choices(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}):
            self.assertIn("(CLAUDE_CODE_AUTO_COMPACT_WINDOW)", self.install())
        (self.claude.parent / ".claude.json").write_text(json.dumps({"autoCompactEnabled": False}))
        self.assertIn("(autoCompactEnabled false)", self.install())
        self.assertNotIn("autoCompactWindow", self.settings_now())

    def test_uninstall_removes_the_value_install_set(self):
        self.settings.write_text(json.dumps({"model": "opus"}))
        self.install()
        self.uninstall()
        self.assertNotIn("autoCompactWindow", self.settings_now())
        self.assertEqual("opus", self.settings_now()["model"])

    def test_uninstall_keeps_a_value_changed_since_and_one_install_never_set(self):
        self.install()
        self.settings.write_text(json.dumps({"autoCompactWindow": 400000}))
        self.uninstall()
        self.assertEqual({"autoCompactWindow": 400000}, self.settings_now())
        (Path(os.environ["OLIVERCODE_HOME"]) / health_checks.AUTO_COMPACT_RECORD).unlink()
        self.settings.write_text(json.dumps({"autoCompactWindow": 183000}))
        self.uninstall()
        self.assertEqual({"autoCompactWindow": 183000}, self.settings_now())

    def test_the_uninstall_command_takes_it_out_and_deletes_a_file_install_made(self):
        self.install()
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "_trash_dir", return_value=self.claude.parent / "Trash"), \
                mock.patch.object(cmd_install, "_unset_hooks", return_value=([], False)), \
                mock.patch.object(cmd_install, "_queue_shim"), mock.patch.object(cmd_install, "remove_jobs", return_value=[]):
            _, out = quiet(cmd_install.command_uninstall, REPO_ROOT)
        self.assertIn("[REMOVED] autoCompactWindow 283000", out)
        self.assertFalse(self.settings.exists())


class RetiredCityShortcut(unittest.TestCase):
    """Install writes no City shortcut and no page, removes the one an earlier install added, and leaves the owner's own files; uninstall removes an earlier one too (#1560)."""

    def setUp(self):
        root = temp_dir(self)
        self.claude = root / ".claude"
        self.desktop = root / "Desktop"
        self.desktop.mkdir()
        self.home = root / "home"
        self.page = self.home / "city.html"
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(root / "olivercode.local.json"), "OLIVERCODE_HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)

    def install(self) -> str:
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "_desktop", return_value=self.desktop), \
                mock.patch.object(cmd_install, "owner_terminal", return_value=False), \
                mock.patch.object(cmd_install, "_schedule_jobs"), mock.patch.object(cmd_install, "_queue_shim"):
            _, out = quiet(cmd_install.command_install, REPO_ROOT)
        return out

    def uninstall(self) -> str:
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "_desktop", return_value=self.desktop), \
                mock.patch.object(cmd_install, "_trash_dir", return_value=self.home.parent / "Trash"), \
                mock.patch.object(cmd_install, "_unset_hooks", return_value=([], False)), \
                mock.patch.object(cmd_install, "_queue_shim"), mock.patch.object(cmd_install, "_claude_settings"), \
                mock.patch.object(cmd_install, "remove_jobs", return_value=[]):
            _, out = quiet(cmd_install.command_uninstall, REPO_ROOT)
        return out

    def record(self, city_shortcut: bool) -> None:
        """The install record an earlier install left, saying whether that install added the City shortcut."""
        self.claude.mkdir(parents=True, exist_ok=True)
        (self.claude / cmd_install.INSTALL_RECORD).write_text(json.dumps({"links": {}, "city_shortcut": city_shortcut}))

    def shortcut(self) -> Path:
        return self.desktop / cmd_install.CITY_SHORTCUT

    def webloc(self) -> Path:
        return self.desktop / cmd_install.CITY_SHORTCUT_WEBLOC

    def test_a_new_machine_gets_no_city_shortcut_and_no_page(self):
        out = self.install()
        self.assertFalse(self.shortcut().is_symlink() or self.shortcut().exists())
        self.assertFalse(self.page.exists())
        self.assertNotIn("City", out)

    def test_an_earlier_shortcut_is_removed_once_and_the_record_drops_the_key(self):
        self.record(True)
        self.shortcut().symlink_to(self.page)
        out = self.install()
        self.assertFalse(self.shortcut().is_symlink())
        self.assertEqual(["  [REMOVED] ~/Desktop/OliverCode City.html"], [line for line in out.splitlines() if "REMOVED" in line])
        self.assertNotIn("city_shortcut", json.loads((self.claude / cmd_install.INSTALL_RECORD).read_text()))
        self.assertNotIn("City", self.install())

    def test_uninstall_before_the_next_install_removes_an_earlier_link_or_webloc(self):
        self.record(True)
        self.shortcut().symlink_to(self.page)
        out = self.uninstall()
        self.assertFalse(self.shortcut().is_symlink())
        self.assertIn("[REMOVED] ~/Desktop/OliverCode City.html", out)
        self.record(True)
        with self.webloc().open("wb") as f:
            plistlib.dump({"URL": self.page.as_uri()}, f)
        self.uninstall()
        self.assertFalse(self.webloc().exists())

    def test_the_owners_own_files_stay_through_install_and_uninstall(self):
        self.shortcut().symlink_to(self.home / "other.html")  # no record: a link to another page
        with self.webloc().open("wb") as f:
            plistlib.dump({"URL": "https://example.invalid/"}, f)
        self.install()
        self.uninstall()
        self.assertTrue(self.shortcut().is_symlink())
        self.assertTrue(self.webloc().is_file())
        self.shortcut().unlink()
        self.shortcut().write_text("the owner's own\n")  # a regular file under the shortcut's name, with the record saying install added one
        self.record(True)
        self.install()
        self.assertEqual("the owner's own\n", self.shortcut().read_text())
        self.record(True)
        self.uninstall()
        self.assertEqual("the owner's own\n", self.shortcut().read_text())
        self.assertTrue(self.webloc().is_file())


class UninstallLeavesNothing(unittest.TestCase):
    """Uninstall unsets the hooksPath sync-hooks set in OliverCode, each private repo and each adopted repo, and moves the OliverCode home to the Trash last (#1375)."""

    def setUp(self):
        self.root = temp_dir(self, resolve=True)
        self.claude, self.desktop, self.trash = self.root / ".claude", self.root / "Desktop", self.root / "Trash"
        self.desktop.mkdir()
        self.home = self.root / "oc-home"
        self.home.mkdir()
        (self.home / "run.log").write_text("ran\n")
        self.oc = self.git("oc", ".githooks")
        self.mine = self.git("private", ".githooks")
        self.theirs = self.git("theirs", "custom-hooks")
        self.added = self.git("added", ".githooks")  # adopted: under repoRoot, not in privateRepos, with the standards file
        self.added_theirs = self.git("added-theirs", "custom-hooks")
        for repo in (self.added, self.added_theirs):
            (repo / "QUALITY_BASELINE.md").write_text("standards\n")
        (self.root / "local.json").write_text(json.dumps({"repoRoot": str(self.root), "privateRepos": {"private": str(self.mine), "theirs": str(self.theirs)}}))
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_LOCAL_CONFIG": str(self.root / "local.json")})
        patch.start()
        self.addCleanup(patch.stop)

    def git(self, name, hooks_path):
        repo = self.root / name
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", hooks_path], check=True)
        return repo

    def hooks_path(self, repo) -> str:
        return subprocess.run(["git", "-C", str(repo), "config", "--get", "core.hooksPath"], capture_output=True, text=True).stdout.strip()

    def uninstall(self) -> str:
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "_desktop", return_value=self.desktop), \
                mock.patch.object(cmd_install, "_trash_dir", return_value=self.trash), \
                mock.patch.object(cmd_install, "_queue_shim"), mock.patch.object(cmd_install, "_claude_settings"), \
                mock.patch.object(cmd_install, "remove_jobs", return_value=[]):
            _, out = quiet(cmd_install.command_uninstall, self.oc)
        return out

    def test_the_hooks_path_sync_hooks_set_is_unset_in_olivercode_each_private_and_each_added_repo(self):
        out = self.uninstall()
        self.assertEqual("", self.hooks_path(self.oc))
        self.assertEqual("", self.hooks_path(self.mine))
        self.assertEqual("", self.hooks_path(self.added))
        self.assertIn("[OK] OliverCode: core.hooksPath unset", out)
        self.assertIn("[OK] added: core.hooksPath unset", out)

    def test_a_hooks_path_the_owner_set_elsewhere_stays(self):
        out = self.uninstall()
        self.assertEqual("custom-hooks", self.hooks_path(self.theirs))
        self.assertIn("[KEPT] theirs: core.hooksPath is custom-hooks", out)
        self.assertEqual("custom-hooks", self.hooks_path(self.added_theirs))
        self.assertIn("[KEPT] added-theirs: core.hooksPath is custom-hooks", out)

    def test_the_home_moves_to_the_trash_and_the_last_line_names_it(self):
        out = self.uninstall()
        self.assertFalse(self.home.exists())
        self.assertEqual("ran\n", (self.trash / "oc-home" / "run.log").read_text())
        self.assertEqual(f"OliverCode home moved to the Trash: {self.trash / 'oc-home'}", out.splitlines()[-1])

    def test_a_home_already_in_the_trash_is_kept_and_the_new_one_gets_a_number(self):
        (self.trash / "oc-home").mkdir(parents=True)
        out = self.uninstall()
        self.assertTrue((self.trash / "oc-home 2" / "run.log").is_file())
        self.assertTrue((self.trash / "oc-home").is_dir())
        self.assertIn(str(self.trash / "oc-home 2"), out.splitlines()[-1])

    def test_nothing_is_left_for_the_owner_to_do(self):
        out = self.uninstall()
        self.assertNotIn("Next:", out)
        self.assertNotIn("Merge", out)

    def test_a_second_uninstall_finds_the_home_already_gone(self):
        self.uninstall()
        out = self.uninstall()
        self.assertIn("[ABSENT] OliverCode home", out.splitlines()[-1])


class UpdateExplainsItself(unittest.TestCase):
    """Install says what the daily job changes and names each task or agent that calls a removed command, and reads both without changing them (#1728)."""

    def setUp(self):
        root = temp_dir(self)
        self.tasks = root / "scheduled-tasks"
        self.agents = root / "LaunchAgents"
        self.tasks.mkdir()
        self.agents.mkdir()

    def task(self, name: str, text: str) -> Path:
        folder = self.tasks / name
        folder.mkdir(exist_ok=True)
        (folder / "SKILL.md").write_text(text, encoding="utf-8")
        return folder / "SKILL.md"

    def agent(self, label: str, args: list[str]) -> Path:
        path = self.agents / f"{label}.plist"
        path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": args}))
        return path

    def scan(self) -> str:
        _, out = quiet(cmd_install._removed_callers, self.tasks, self.agents)
        return out

    def test_the_daily_job_names_each_change_it_makes_and_no_handed_off_chat(self):
        daily = next(job for job in cmd_install.install_jobs() if job.name == "daily maintenance job")
        for words in ("adopted repo", "setup and hook repairs", "without pushing them", "`olivercode maintain --unschedule`"):
            self.assertIn(words, daily.changes)
        self.assertNotIn("handed-off", daily.changes)

    def test_a_task_that_calls_a_removed_command_is_named_with_its_replacement_and_left_unchanged(self):
        skill = self.task("nightly-report", "Run `olivercode gated -- make check` each night.\n")
        before = skill.read_bytes()
        out = self.scan()
        self.assertIn("nightly-report runs `olivercode gated`", out)
        self.assertIn("CHECK && COMMAND", out)
        self.assertEqual(skill.read_bytes(), before)
        for command, replacement in (("board groom", "heads down run"), ("board sync", "backlog skill"), ("decisions", "owner done ID --answer"), ("rule", "owner-rules.json")):
            with self.subTest(command):
                self.task(f"old-{command.replace(' ', '-')}", f"Run `olivercode {command}` each night.\n")
                out = self.scan()
                self.assertIn(f"runs `olivercode {command}`", out)
                self.assertIn(replacement, out)

    def test_a_launch_agent_whose_removed_command_is_a_separate_argument_is_named(self):
        plist = self.agent("com.example.queue-runner", ["/Users/me/OliverCode/scripts/olivercode", "queue", "--", "gh", "issue"])
        before = plist.read_bytes()
        out = self.scan()
        self.assertIn("com.example.queue-runner runs `olivercode queue`", out)
        self.assertEqual(plist.read_bytes(), before)

    def test_nothing_is_printed_when_no_task_or_agent_calls_a_removed_command(self):
        self.task("weekly", "Run `olivercode health` and `olivercode maintain --fix`.\n")
        self.agent("com.example.ok", ["/usr/bin/true"])
        self.assertEqual(self.scan(), "")

    def test_a_word_that_only_looks_like_a_removed_command_is_not_named(self):
        self.task("digest", "olivercode runs nightly and prints the digest.\n")
        self.assertEqual(self.scan(), "")

    def test_a_file_that_cannot_be_read_gets_one_not_checked_line_and_the_rest_are_still_checked(self):
        (self.tasks / "broken").mkdir()
        (self.tasks / "broken" / "SKILL.md").mkdir()  # a folder where the file belongs cannot be read as text
        (self.agents / "com.example.garbled.plist").write_bytes(b"not a plist")
        self.task("nightly", "olivercode init-fleet\n")
        out = self.scan()
        self.assertEqual(out.count("[NOT CHECKED]"), 2)
        self.assertIn("broken", out)
        self.assertIn("nightly runs `olivercode init-fleet`", out)

    def test_install_scans_the_user_tasks_and_agents_after_it_lists_the_jobs(self):
        with mock.patch.object(cmd_install.launchd, "supported", return_value=False), \
                mock.patch.object(cmd_install, "_removed_callers") as scan:
            quiet(cmd_install._schedule_jobs)
        home = Path.home()
        scan.assert_called_once_with(home / ".claude" / "scheduled-tasks", cmd_install.launchd.agents_dir(home))


class InstallLeavesARow(unittest.TestCase):
    """Every install writes one row with its exit code and, on a failure, a fixed word for the step, and nothing that names this computer (#1731).
    An update from an older release runs this install, so it leaves the row too."""

    def setUp(self):
        root = temp_dir(self, resolve=True)
        self.claude, self.home = root / ".claude", root / "oc-home"
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_LOCAL_CONFIG": str(root / "local.json")})
        patch.start()
        self.addCleanup(patch.stop)

    def install(self) -> tuple[int, str]:
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "owner_terminal", return_value=False), \
                mock.patch.object(cmd_install, "_schedule_jobs"), mock.patch.object(cmd_install, "_queue_shim"), \
                mock.patch.object(cmd_install, "_inherit_memory"), mock.patch.object(claude_settings, "keeps_memory", return_value=False):
            return quiet(cmd_install.command_install, REPO_ROOT)

    def row(self) -> dict:
        rows = [json.loads(line) for line in (self.home / "run-log.jsonl").read_text().splitlines()]
        (row,) = [r for r in rows if r.get("check") == "install"]
        self.assertLessEqual(set(row), {"commit", "check", "code", "step", "at"})
        return row

    def test_an_install_that_finishes_leaves_one_row_that_says_it_passed(self):
        self.assertEqual(0, self.install()[0])
        self.assertEqual((0, None), (self.row()["code"], self.row().get("step")))
        self.assertFalse(cmd_install.install_is_behind(self.claude, REPO_ROOT))  # and the session start has no install line (#1824)

    def test_a_step_that_stops_install_is_named(self):
        self.claude.write_text("a file where the folder belongs\n")
        self.assertEqual(1, self.install()[0])
        self.assertEqual((1, "claude-dir"), (self.row()["code"], self.row()["step"]))

    def test_the_first_step_that_fails_while_install_goes_on_is_named(self):
        self.claude.mkdir()
        (self.claude / "settings.json").write_text("not json")
        with mock.patch.object(cmd_install, "_broken_links", return_value=["gone"]):
            self.assertEqual(1, self.install()[0])
        self.assertEqual((1, "settings"), (self.row()["code"], self.row()["step"]))
        self.assertTrue(cmd_install.install_is_behind(self.claude, REPO_ROOT))

    def test_a_step_that_raises_is_named_without_its_error_text(self):
        with mock.patch.object(cmd_install, "close_fleet_sync_items", side_effect=RuntimeError("secret path")), self.assertRaises(RuntimeError):
            self.install()
        self.assertEqual((1, "jobs"), (self.row()["code"], self.row()["step"]))
        self.assertNotIn("secret", (self.home / "run-log.jsonl").read_text())

    def test_a_log_that_cannot_be_written_changes_neither_the_exit_status_nor_the_output(self):
        self.install()  # the first run prints its links as new, so compare two later ones
        expected = self.install()
        (self.home / "run-log.jsonl").unlink()
        (self.home / "run-log.jsonl").mkdir()
        self.assertEqual(expected, self.install())

    def test_a_home_that_cannot_be_made_ends_install_with_its_own_error(self):
        self.home.write_text("a file where the folder belongs\n")
        with self.assertRaises(FileExistsError):
            self.install()


class SessionCheckKeepsAFailure(unittest.TestCase):
    """A session check that fails open keeps its stderr line, gains one hook-crash line that names it and lets the session start (#1731)."""

    def setUp(self):
        self.session = load_script("scripts/hooks/session_check.py", "session_check_1731")
        self.log = temp_dir(self) / "failures.log"
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_FAILURE_LOG": str(self.log)})
        patch.start()
        self.addCleanup(patch.stop)

    def lines(self) -> list[list[str]]:
        return [line.split("\t") for line in self.log.read_text().splitlines()]

    def test_a_check_that_raises_is_recorded_by_name_and_says_nothing_more_to_the_session(self):
        with mock.patch.dict(sys.modules, {"gh_budget": mock.Mock(refusal=mock.Mock(side_effect=ValueError("boom")))}), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual([], self.session.gh_notes())
        self.assertIn("session_check: rate-limit note failed open: ValueError: boom", err.getvalue())
        ((_, _, gate, reason),) = self.lines()
        self.assertEqual(("hook-crash", "session_check: rate-limit note: ValueError('boom')"), (gate, reason))

    def test_a_check_inside_notes_that_raises_is_named_and_the_other_notes_stay(self):
        boom = mock.Mock(side_effect=RuntimeError("boom"))
        for check, target in (("rule link check", (Path, "is_symlink")), ("commit gate check", (self.session.repo_gates, "gate_problem"))):
            self.log.unlink(missing_ok=True)
            with self.subTest(check), mock.patch.object(*target, boom), mock.patch.object(self.session.repo_gates, "has_gates", return_value=True), \
                    mock.patch.object(self.session, "headless", return_value=True), mock.patch.object(self.session, "gh_notes", return_value=["held"]), \
                    mock.patch.object(self.session, "checkout_notes", return_value=[]), mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(["held"], self.session.notes(REPO_ROOT, self.log.parent))
                self.assertEqual([f"session_check: {check}: RuntimeError('boom')"], [row[3] for row in self.lines()])

    def test_an_install_check_that_raises_is_recorded_and_says_nothing_to_the_session(self):
        with mock.patch.object(cmd_install, "install_is_behind", side_effect=OSError("boom")), \
                mock.patch.object(self.session, "headless", return_value=False), mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual([], self.session.install_notes(self.log.parent))
        self.assertEqual(["session_check: install check: OSError('boom')"], [row[3] for row in self.lines()])

    def test_a_failure_log_that_cannot_be_written_still_lets_the_check_fail_open(self):
        self.log.mkdir()
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.session.failed_open("session_check", ValueError("boom"))
        self.assertIn("session_check failed open: ValueError: boom", err.getvalue())

    def test_an_error_outside_each_check_still_starts_the_session_and_is_recorded(self):
        done = run_hook(REPO_ROOT / "scripts" / "hooks" / "session_check.py", "[]", raw=True)  # a list has no .get
        self.assertEqual((0, ""), (done.returncode, done.stdout))
        self.assertEqual(["hook-crash"], [row[2] for row in self.lines()])
        self.assertTrue(self.lines()[0][3].startswith("session_check: AttributeError"))


if __name__ == "__main__":
    unittest.main()
