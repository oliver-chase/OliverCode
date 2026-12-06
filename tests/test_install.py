"""Install asks nothing and makes no fleet repo, uninstall leaves nothing behind, the install log row says how install ended, and a failing session check still lets the session start (#993, #1282)."""

import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, clean_compact_env, git, load_script, quiet, run_hook, run_install, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import claude_settings, cmd_install, health_checks  # noqa: E402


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
                mock.patch("lib.board_api.read_fields", return_value={"ownerType": "User"}), \
                mock.patch("lib.cmd_fleet.command_backlog_setup", side_effect=lambda argv: applied.append(argv) or 0) as setup:
            problem, out = quiet(cmd_install.board_step, [("widget", widget), ("gadget", gadget)])
        self.assertEqual("", problem)
        setup.assert_called_once_with([str(widget), "--apply"])
        self.assertEqual("# widget\n", (widget / "CLAUDE.md").read_text())  # the board step names no config in CLAUDE.md (#2271)
        self.assertIn("projects/3", out)

    def test_a_config_naming_another_owners_repo_is_set_up_and_one_naming_this_repo_is_left_alone(self):
        cases = [("someone", "https://github.com/me/widget.git", True), ("me", "git@github.com:me/widget.git", False)]
        for owner, remote, set_up in cases:
            with self.subTest(owner=owner):
                repo = temp_dir(self) / "widget"
                (repo / "docs").mkdir(parents=True)
                (repo / "CLAUDE.md").write_text("# widget\n")
                config = {"repoOwner": owner, "repoName": "widget", "projectOwner": owner, "projectNumber": 3, "projectId": "PVT_x"}
                (repo / "docs" / "backlog-config.json").write_text(json.dumps(config))
                scratch_repo(repo)
                git(repo, "remote", "add", "origin", remote)
                with self.gh(0), mock.patch("lib.cmd_fleet.command_backlog_setup", return_value=0) as setup:
                    problem, _ = quiet(cmd_install.board_step, [("widget", repo)])
                self.assertEqual("", problem)
                if set_up:
                    setup.assert_called_once_with([str(repo), "--apply"])
                else:
                    setup.assert_not_called()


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
            self.assertIn("keeps", out)
            self.assertIn("DESIGN.md", out)
            (suite / "docs" / "DESIGN.md").write_text("other\n")
            _, out = quiet(health_checks._check_voice_copies, oc, skills)
            self.assertIn("changes", out)
            self.assertIn("DESIGN.md", out)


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
        self.board = mock.Mock()
        return run_install(self.claude, terminal, board_step=self.board)[1]

    def test_a_user_install_gives_the_checkout_no_board_and_names_the_board_line_for_their_repos(self):
        out = self.install()
        self.board.assert_not_called()
        self.assertIn("olivercode backlog-setup DIR --apply", out)

    def test_a_maintainer_install_in_the_owner_terminal_runs_the_board_step_for_the_checkout_it_installs(self):
        self.config.write_text(json.dumps({"engineBranch": "staging"}))
        with mock.patch.object(cmd_install, "OC_ROOT", self.root / "module-checkout"):  # install runs for REPO_ROOT, not the module's OC_ROOT (#2271)
            self.install()
        self.board.assert_called_once_with([("OliverCode", REPO_ROOT)])

    def test_install_from_a_session_or_a_pipe_names_each_step_only_the_owner_can_take(self):
        out = self.install(terminal=False)
        for step in ("gh auth login", "gh auth refresh -s project", "Claude Code", "git config --global user.name", "git config --global user.email"):
            self.assertIn(step, out)

    def test_a_first_install_at_the_owner_terminal_links_the_shipped_design_and_names_nothing_as_new(self):
        out = self.install()
        self.assertEqual((REPO_ROOT / "docs" / "DESIGN.md").resolve(), (self.claude / "DESIGN.md").resolve())
        self.assertNotIn("New in this OliverCode", out)  # a first install names nothing as new (#1825)

    def test_a_record_from_a_release_with_no_names_lists_each_mode_and_each_skill_it_did_not_link(self):
        skills = list(cmd_install.shipped_features(REPO_ROOT)["skills"])
        self.claude.mkdir(parents=True)
        (self.claude / cmd_install.INSTALL_RECORD).write_text(json.dumps({"links": {f"skills/{skills[0]}": "x"}}))
        out = self.install()
        self.assertEqual({"links", "shipped", "stamp"}, set(json.loads((self.claude / cmd_install.INSTALL_RECORD).read_text())))  # the record install writes holds only these keys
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
        record["shipped"]["commands"].remove("watch")
        record["shipped"]["skills"].remove(skill)
        record["shipped"]["modes"].remove("stop")
        path.write_text(json.dumps(record))
        out = self.install()
        self.assertIn("    watch: ", out)
        self.assertIn(f"    {skill}: ", out)
        self.assertIn("    stop: ", out)
        self.assertNotIn("    heads down: ", out)
        self.assertNotIn("New in this OliverCode", self.install())

    def test_a_design_file_in_the_config_is_linked(self):
        own = self.root / "mine.md"
        own.write_text("mine\n")
        self.config.write_text(json.dumps({"designFile": str(own)}))
        self.install()
        self.assertEqual(own.resolve(), (self.claude / "DESIGN.md").resolve())

    def test_the_settings_copy_follows_the_claude_link_and_never_overwrites_an_existing_file(self):
        cases = [  # the CLAUDE.md link names the prior checkout or this one, the prior settings, this checkout's settings, the expected config, the copy count
            ("prior", '{"maxBuilders": 3}', None, {"maxBuilders": 3}, 1),  # a second checkout copies the settings the link names
            ("prior", '{"maxBuilders": 3}', '{"maxBuilders": 1}', {"maxBuilders": 1}, 0),  # an existing settings file is never overwritten
            ("prior", None, None, None, 0),  # nothing is copied when the other has no settings
            ("here", None, None, None, 0),  # nothing is copied when the link names this checkout
        ]
        for link, prior_settings, own, expected, copies in cases:
            with self.subTest(link=link, prior=prior_settings, own=own):
                shutil.rmtree(self.claude, ignore_errors=True)
                self.config.unlink(missing_ok=True)
                (self.prior / "olivercode.local.json").unlink(missing_ok=True)
                self.claude.mkdir()
                (self.claude / "CLAUDE.md").symlink_to((self.prior if link == "prior" else REPO_ROOT) / "CLAUDE.md")
                if prior_settings:
                    (self.prior / "olivercode.local.json").write_text(prior_settings)
                if own:
                    self.config.write_text(own)
                out = self.install()
                if expected is None:
                    self.assertFalse(self.config.is_file())
                else:
                    self.assertEqual(expected, json.loads(self.config.read_text()))
                self.assertEqual(copies, out.count("[COPIED]"))
                self.assertEqual((REPO_ROOT / "CLAUDE.md").resolve(), (self.claude / "CLAUDE.md").resolve())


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

    def test_a_checkout_with_its_own_memory_folder_keeps_it(self):
        (self.prior / ".claude-optimization" / "memory").mkdir(parents=True)
        (self.prior / ".claude-optimization" / "memory" / "MEMORY.md").write_text("theirs\n")
        mine = self.oc / ".claude-optimization" / "memory"
        mine.mkdir(parents=True)
        (mine / "MEMORY.md").write_text("mine\n")
        cmd_install._inherit_memory(self.oc, self.claude)
        self.assertFalse(mine.is_symlink())
        self.assertEqual("mine\n", (mine / "MEMORY.md").read_text())

    def test_a_checkout_with_no_memory_folder_links_to_the_prior_checkouts_and_names_it(self):
        prior_memory = self.prior / ".claude-optimization" / "memory"
        prior_memory.mkdir(parents=True)
        _, out = quiet(cmd_install._inherit_memory, self.oc, self.claude)
        memory = self.oc / ".claude-optimization" / "memory"
        self.assertTrue(memory.is_symlink())
        self.assertEqual(os.path.realpath(prior_memory), os.path.realpath(memory))
        self.assertIn(f"[LINKED] .claude-optimization/memory to {os.path.realpath(prior_memory)}", out)

    def test_a_claude_link_to_a_prior_checkout_with_no_memory_folder_links_nothing(self):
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
        return run_install(self.claude, True, keeps_memory=keeps, _inherit_local_config=None)[1]

    def settings_now(self) -> dict:
        return json.loads(self.settings.read_text())

    def test_a_checkout_that_keeps_the_memory_sets_it_false_says_so_and_records_it(self):
        out = self.install(keeps=True)
        self.assertIs(False, self.settings_now()[claude_settings.AUTO_MEMORY])
        self.assertIn("[SET] autoMemoryEnabled", out)
        self.assertIn('"autoMemoryEnabled": true', out)
        self.assertTrue(cmd_install._install_record().get("added") is True)

    def test_a_clone_with_no_memory_folder_gets_no_setting_and_no_line(self):
        out = self.install(keeps=False)
        self.assertNotIn(claude_settings.AUTO_MEMORY, self.settings_now())
        self.assertNotIn("autoMemoryEnabled", out)
        self.assertFalse(cmd_install._install_record().get("added") is True)

    def test_a_value_the_owner_set_stays_and_install_says_so(self):
        for value in (True, False):
            self.settings.write_text(json.dumps({claude_settings.AUTO_MEMORY: value}))
            out = self.install(keeps=True)
            self.assertIs(value, self.settings_now()[claude_settings.AUTO_MEMORY])
            self.assertIn("[KEPT] autoMemoryEnabled", out)
            self.assertFalse(cmd_install._install_record().get("added") is True)

    def test_auto_memory_already_written_holds_the_setting_back_and_install_counts_the_folders(self):
        (self.projects / "a" / "memory").mkdir(parents=True)
        (self.projects / "a" / "memory" / "MEMORY.md").write_text("x\n")
        (self.projects / "b" / "memory").mkdir(parents=True)
        (self.projects / "b" / "memory" / "notes.md").write_text("y\n")
        (self.projects / "c" / "memory").mkdir(parents=True)  # empty, so it holds no file and is not counted
        out = self.install(keeps=True)
        self.assertNotIn(claude_settings.AUTO_MEMORY, self.settings_now())
        self.assertIn("[HELD] autoMemoryEnabled", out)
        self.assertIn("2 folder(s)", out)
        self.assertFalse(cmd_install._install_record().get("added") is True)

    def test_uninstall_takes_out_only_the_setting_install_added(self):
        kept = {"model": "opus", "autoCompactWindow": 400000}  # a window already set, so install adds none (#1749)
        self.settings.write_text(json.dumps(kept))
        self.install(keeps=True)
        self.assertEqual("removed", claude_settings.remove(self.settings, auto_memory=cmd_install._install_record().get("added") is True,
                                                           allow=list(cmd_install._install_record().get("allow") or [])))
        self.assertEqual(kept, self.settings_now())


class AutoCompactWindow(unittest.TestCase):
    """Install sets Claude Code's autoCompactWindow where nothing sets one or turns auto-compaction off, records it, and uninstall
    takes out only the value it set (#1749)."""

    def setUp(self):
        root = temp_dir(self, resolve=True)
        self.claude = root / ".claude"
        self.claude.mkdir()
        self.settings = self.claude / "settings.json"
        patches = (mock.patch.dict(os.environ, {**clean_compact_env(), "OLIVERCODE_HOME": str(root / "oc-home"), "OLIVERCODE_LOCAL_CONFIG": str(root / "local.json")}, clear=True),
                   mock.patch.object(health_checks, "MANAGED_SETTINGS", root / "managed.json"))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def install(self) -> str:
        return run_install(self.claude, keeps_memory=False, _inherit_local_config=None)[1]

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
        self.assertIn("[SET] autoCompactWindow 283000", out)
        self.assertIn("replacing 183000", out)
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
        self.install()
        self.assertEqual(400000, self.settings_now()["autoCompactWindow"])
        self.assertEqual(record, health_checks.auto_compact_record())

    def test_a_lower_window_install_has_no_record_of_stays_and_its_kept_line_names_the_fix(self):
        self.settings.write_text(json.dumps({"autoCompactWindow": 200000}))
        out = self.install()
        self.assertEqual(200000, self.settings_now()["autoCompactWindow"])
        self.assertEqual({}, health_checks.auto_compact_record())
        self.assertIn("[KEPT] autoCompactWindow 200000", out)
        self.assertIn("delete the autoCompactWindow line", out)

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
                mock.patch.object(cmd_install, "_launcher"), mock.patch.object(cmd_install, "remove_jobs", return_value=[]):
            _, out = quiet(cmd_install.command_uninstall, REPO_ROOT)
        self.assertIn("[REMOVED] autoCompactWindow 283000", out)
        self.assertFalse(self.settings.exists())


class UninstallLeavesNothing(unittest.TestCase):
    """Uninstall unsets the hooksPath sync-hooks set in OliverCode, each private repo and each adopted repo, and moves the OliverCode home to the Trash last (#1375)."""

    def setUp(self):
        self.root = temp_dir(self, resolve=True)
        self.claude, self.trash = self.root / ".claude", self.root / "Trash"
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
        repo = scratch_repo(self.root / name)
        git(repo, "config", "core.hooksPath", hooks_path)
        return repo

    def hooks_path(self, repo) -> str:
        return git(repo, "config", "--get", "core.hooksPath", check=False).stdout.strip()

    def uninstall(self, platform="darwin") -> str:
        with mock.patch.object(cmd_install, "_claude_dir", return_value=self.claude), \
                mock.patch.object(cmd_install, "_trash_dir", return_value=self.trash), \
                mock.patch.object(cmd_install.sys, "platform", platform), \
                mock.patch.object(cmd_install, "_launcher"), mock.patch.object(cmd_install, "_claude_settings"), \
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
        self.assertIn(f"moved to the Trash: {self.trash / 'oc-home'}", out.splitlines()[-1])
        self.assertIn("Cmd+Shift+.", out.splitlines()[-1])

    def test_off_a_mac_the_home_stays_and_no_trash_folder_is_made(self):
        out = self.uninstall(platform="linux")
        self.assertTrue(self.home.is_dir())
        self.assertFalse(self.trash.exists())
        self.assertIn(f"[KEPT] OliverCode home {self.home} is left in place", out)

    def test_a_home_already_in_the_trash_is_kept_and_the_new_one_gets_a_number(self):
        (self.trash / "oc-home").mkdir(parents=True)
        out = self.uninstall()
        self.assertTrue((self.trash / "oc-home 2" / "run.log").is_file())
        self.assertTrue((self.trash / "oc-home").is_dir())
        self.assertIn(str(self.trash / "oc-home 2"), out.splitlines()[-1])

    def test_a_second_uninstall_finds_the_home_already_gone(self):
        self.uninstall()
        out = self.uninstall()
        self.assertIn("[ABSENT] OliverCode home", out.splitlines()[-1])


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
        return run_install(self.claude, keeps_memory=False)

    def row(self) -> dict:
        rows = [json.loads(line) for line in (self.home / "run-log.jsonl").read_text().splitlines()]
        (row,) = [r for r in rows if r.get("check") == "install"]
        self.assertLessEqual(set(row), {"commit", "check", "code", "step", "at"})
        return row

    def test_an_install_that_finishes_leaves_one_row_that_says_it_passed(self):
        self.assertEqual(0, self.install()[0])
        row = self.row()
        self.assertEqual((0, None), (row["code"], row.get("step")))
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
        with mock.patch.object(cmd_install, "_retire_removed_jobs", side_effect=RuntimeError("secret path")), self.assertRaises(RuntimeError):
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
