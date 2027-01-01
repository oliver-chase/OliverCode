"""Install and uninstall: links, settings, jobs, memory folders and the install log row.

Every test here proves a harm the code must guard against: destroying the owner's rules or
settings, overwriting an earlier backup or Trash entry, overriding a choice the owner made,
removing a link, hook or job that is not install's own, setting or unsetting core.hooksPath
outside this checkout or over the owner's own value, running the board step before gh is
signed in, and leaking an exception's text into the session or the log.
"""

import contextlib
import io
import json
import os
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, clean_compact_env, gh_auth_answer, git, load_script, quiet, run_hook, run_install, run_uninstall, scratch_repo, temp_dir

from lib import claude_settings, cmd_ghreplay, cmd_install, health_chat, health_topology, owner_queue  # noqa: E402
from _fleet_case import CheckoutHomeCase  # noqa: E402


class BoardStep(unittest.TestCase):
    """Install gives each registered repo its board once gh is ready, and stops before any board when it is not (#994)."""

    def gh(self, code, scopes="'project', 'repo'"):
        return mock.patch.object(health_topology, "_gh_auth_status", return_value=gh_auth_answer(code, scopes))

    def test_a_signed_out_gh_stops_the_board_step_before_any_repo(self):
        repo = temp_dir(self) / "widget"
        repo.mkdir()
        with self.gh(1), mock.patch("lib.cmd_fleet.command_backlog_setup") as setup:
            quiet(cmd_install.board_step, [("widget", repo)])
        setup.assert_not_called()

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

    def install(self) -> str:
        return run_install(self.claude, True)[1]

    def test_the_maintainer_setup_moves_to_staging_and_keeps_a_main_checkout(self):
        repo = scratch_repo(self.root / "engine", branch="main")
        git(repo, "commit", "-q", "--allow-empty", "-m", "first")
        git(repo, "branch", "staging")
        quiet(cmd_install._maintainer, repo)
        self.assertEqual("staging", git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip())
        view = self.root / "engine-main"
        self.assertEqual("main", git(view, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip())
        self.assertEqual("staging", json.loads(self.config.read_text())["engineBranch"])

    def test_an_existing_voice_and_design_file_are_not_replaced(self):
        self.claude.mkdir()
        (self.claude / "VOICE.md").write_text("my voice")
        (self.claude / "DESIGN.md").write_text("my design")
        self.assertNotRegex(self.install(), r"(?i)terminal|olivercode (where|watch)")
        self.assertEqual((self.claude / "VOICE.md").read_text(), "my voice")
        self.assertEqual((self.claude / "DESIGN.md").read_text(), "my design")
        self.assertFalse((self.claude / "VOICE.md").is_symlink())
        self.assertEqual(list(self.claude.glob("VOICE.md.pre-olivercode*")), [])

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
        self.assertEqual("mine\n", (mine / "MEMORY.md").read_text())  # linking over it would read "theirs\n" instead


class AutoMemoryOff(unittest.TestCase):
    """Install sets Claude Code's autoMemoryEnabled false where the checkout keeps the memory sessions read, leaves a value
    the owner set, and holds it back while auto memory already sits under ~/.claude/projects (#1686)."""

    ABSENT = object()

    def setUp(self):
        root = temp_dir(self, resolve=True)
        self.claude = root / ".claude"
        self.claude.mkdir()
        self.settings = self.claude / "settings.json"
        self.projects = self.claude / "projects"
        self.record = root / "oc-home" / cmd_install.AUTO_MEMORY_RECORD
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(root / "oc-home"), "OLIVERCODE_LOCAL_CONFIG": str(root / "local.json")})
        patch.start()
        self.addCleanup(patch.stop)

    def install(self, keeps: bool) -> str:
        return run_install(self.claude, True, keeps_memory=keeps, _inherit_local_config=None)[1]

    def settings_now(self) -> dict:
        return json.loads(self.settings.read_text())

    def test_the_owners_value_or_an_existing_auto_memory_folder_is_never_overridden(self):
        cases = (  # name, keeps_memory, the owner's setting before install (or "held" for folders already holding memory), expected after, did install add it
            ("nothing set, this checkout keeps the memory", True, None, False, True),
            ("nothing set, a clone with no memory folder", False, None, self.ABSENT, False),
            ("the owner already set it true", True, True, True, False),
            ("the owner already set it false", True, False, False, False),
            ("auto memory already written under ~/.claude/projects", True, "held", self.ABSENT, False),
        )
        for name, keeps, before, expected, added in cases:
            with self.subTest(name):
                self.settings.unlink(missing_ok=True)
                shutil.rmtree(self.projects, ignore_errors=True)
                self.record.unlink(missing_ok=True)
                if before in (True, False):
                    self.settings.write_text(json.dumps({claude_settings.AUTO_MEMORY: before}))
                elif before == "held":
                    (self.projects / "a" / "memory").mkdir(parents=True)
                    (self.projects / "a" / "memory" / "MEMORY.md").write_text("x\n")
                self.install(keeps=keeps)
                now = self.settings_now()
                if expected is self.ABSENT:
                    self.assertNotIn(claude_settings.AUTO_MEMORY, now)
                else:
                    self.assertIs(expected, now[claude_settings.AUTO_MEMORY])
                self.assertEqual(added, cmd_install._install_record().get("added") is True)

    def test_uninstall_removes_only_the_setting_install_added(self):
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
                   mock.patch.object(health_chat, "MANAGED_SETTINGS", root / "managed.json"))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def install(self) -> str:
        return run_install(self.claude, keeps_memory=False, _inherit_local_config=None)[1]

    def uninstall(self) -> None:
        quiet(cmd_install._remove_auto_compact, self.settings)

    def settings_now(self) -> dict:
        return json.loads(self.settings.read_text())

    def test_the_owners_already_made_choice_is_named_and_never_overridden(self):
        cases = (({"autoCompactWindow": 500000}, "autoCompactWindow 500000"),
                 ({"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": "auto"}}}, 'modelSettings.claude-opus-5-5.autoCompactWindow "auto"'),
                 ({"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}}, "CLAUDE_CODE_AUTO_COMPACT_WINDOW"),
                 ({"env": {"DISABLE_AUTO_COMPACT": "1"}}, "DISABLE_AUTO_COMPACT"),
                 ({"autoCompactEnabled": False}, "autoCompactEnabled false"))
        for chosen, named in cases:
            with self.subTest(chosen=chosen):
                self.settings.write_text(json.dumps(chosen))
                out = self.install()
                self.assertEqual([f"  [KEPT] auto-compaction is already set ({named}), so install leaves it"],
                                 [line for line in out.splitlines() if "auto-compaction" in line])
                after = self.settings_now()
                after.get("env", {}).pop(claude_settings.PLUGIN_DIRS, None)  # install's own mod entry, kept beside the owner's
                self.assertEqual(chosen, {k: after[k] for k in chosen})
                self.assertEqual({}, health_chat.auto_compact_record())
        self.settings.unlink()  # the last case's choice must not count for the environment checks below
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}):
            self.assertIn("(CLAUDE_CODE_AUTO_COMPACT_WINDOW)", self.install())
        (self.claude.parent / ".claude.json").write_text(json.dumps({"autoCompactEnabled": False}))
        self.assertIn("(autoCompactEnabled false)", self.install())
        self.assertNotIn("autoCompactWindow", self.settings_now())

    def test_a_lower_window_the_owner_set_stays_with_its_fix_named(self):
        self.settings.write_text(json.dumps({"autoCompactWindow": 120000}))
        out = self.install()
        self.assertEqual(120000, self.settings_now()["autoCompactWindow"])
        self.assertEqual({}, health_chat.auto_compact_record())
        self.assertIn("[KEPT] autoCompactWindow 120000", out)
        self.assertIn("delete the autoCompactWindow line", out)

    def test_install_sets_the_window_once_and_moves_the_one_it_set_earlier(self):
        with mock.patch("lib.health_checks._check_install_settings") as dropped:
            out = self.install()
        dropped.assert_not_called()  # install starts no settings check whose result it drops
        self.assertEqual(250000, self.settings_now()["autoCompactWindow"])
        self.assertIn("[SET] autoCompactWindow 250000", out)
        record = health_chat.auto_compact_record()
        self.assertEqual(250000, record["window"])
        out = self.install()  # a repeat with the window install already set writes and prints nothing more
        self.assertNotIn("[SET] autoCompactWindow", out)
        self.assertEqual(record, health_chat.auto_compact_record())

        self.settings.write_text(json.dumps({"model": "opus", "autoCompactWindow": 283000}))
        home = Path(os.environ["OLIVERCODE_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home / health_chat.AUTO_COMPACT_RECORD).write_text(json.dumps({"window": 283000, "at": 1_700_000_000}))
        out = self.install()
        self.assertEqual(250000, self.settings_now()["autoCompactWindow"])
        self.assertEqual("opus", self.settings_now()["model"])
        self.assertIn("replacing 283000", out)
        record = health_chat.auto_compact_record()
        self.assertEqual(250000, record["window"])
        self.assertGreater(record["at"], 1_700_000_000)

    def test_install_writes_the_window_the_user_chose(self):
        with mock.patch.object(health_chat.local_config, "setting", return_value=300000):
            self.assertIn("[SET] autoCompactWindow 300000", self.install())
        self.assertEqual(300000, self.settings_now()["autoCompactWindow"])

    def test_a_window_changed_since_install_set_it_stays_and_the_record_does_not_move(self):
        self.install()
        record = health_chat.auto_compact_record()
        self.settings.write_text(json.dumps({**self.settings_now(), "autoCompactWindow": 400000}))
        self.install()
        self.assertEqual(400000, self.settings_now()["autoCompactWindow"])
        self.assertEqual(record, health_chat.auto_compact_record())

    def test_uninstall_removes_only_the_window_install_set(self):
        self.install()
        self.settings.write_text(json.dumps({"autoCompactWindow": 400000}))  # changed since install set it
        self.uninstall()
        self.assertEqual({"autoCompactWindow": 400000}, self.settings_now())
        (Path(os.environ["OLIVERCODE_HOME"]) / health_chat.AUTO_COMPACT_RECORD).unlink()
        self.settings.write_text(json.dumps({"autoCompactWindow": 283000}))  # install never set this one
        self.uninstall()
        self.assertEqual({"autoCompactWindow": 283000}, self.settings_now())

        self.settings.unlink()  # a window install itself sets, removed by the full uninstall command
        self.install()
        _, out = run_uninstall(self.claude, self.claude.parent / "Trash")
        self.assertIn("[REMOVED] autoCompactWindow 250000", out)
        self.assertFalse(self.settings.exists())

    def test_uninstall_leaves_the_window_and_says_so_when_its_record_was_set_aside(self):
        self.install()
        home = Path(os.environ["OLIVERCODE_HOME"])
        (home / health_chat.AUTO_COMPACT_RECORD).write_text("{not json")
        out = quiet(cmd_install._remove_auto_compact, self.settings)[1]
        self.assertEqual(250000, self.settings_now()["autoCompactWindow"])
        self.assertIn(f"[KEPT] {health_chat.AUTO_COMPACT_RECORD} could not be read and is set aside", out)
        self.assertEqual(1, len(list((home / "backups").glob(health_chat.AUTO_COMPACT_RECORD + ".bad-*"))))


class UninstallLeavesNothing(unittest.TestCase):
    """Uninstall unsets the hooksPath sync-hooks set in OliverCode, each private repo and each adopted repo, keeps an owner's own
    value, and moves the OliverCode home to the Trash last, never overwriting an entry already there (#1375)."""

    # Every test starts from the same five repos; built once per class instead of once per test.
    _REPOS = (("oc", ".githooks"), ("private", ".githooks"), ("theirs", "custom-hooks"),
              ("added", ".githooks"), ("added-theirs", "custom-hooks"))

    @classmethod
    def setUpClass(cls):
        cls._template = Path(tempfile.mkdtemp(prefix="olivercode-uninstall-leaves-"))
        cls.addClassCleanup(shutil.rmtree, cls._template, ignore_errors=True)
        for name, hooks_path in cls._REPOS:
            repo = scratch_repo(cls._template / name)
            git(repo, "config", "core.hooksPath", hooks_path)
        for name in ("added", "added-theirs"):
            (cls._template / name / "QUALITY_BASELINE.md").write_text("standards\n")

    def setUp(self):
        self.root = temp_dir(self, resolve=True)
        self.claude, self.trash = self.root / ".claude", self.root / "Trash"
        self.home = self.root / "oc-home"
        self.home.mkdir()
        (self.home / "run.log").write_text("ran\n")
        self.oc, self.mine, self.theirs, self.added, self.added_theirs = (
            self._copy(name) for name, _ in self._REPOS)
        (self.root / "local.json").write_text(json.dumps({"repoRoot": str(self.root), "privateRepos": {"private": str(self.mine), "theirs": str(self.theirs)}}))
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_LOCAL_CONFIG": str(self.root / "local.json")})
        patch.start()
        self.addCleanup(patch.stop)

    def _copy(self, name):
        dest = self.root / name
        shutil.copytree(self._template / name, dest, symlinks=True)
        return dest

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

    def test_hooks_path_is_unset_only_where_this_checkout_set_it_and_an_owners_value_elsewhere_stays(self):
        self.uninstall()
        self.assertEqual("", self.hooks_path(self.oc))
        self.assertEqual("", self.hooks_path(self.mine))
        self.assertEqual("", self.hooks_path(self.added))
        self.assertEqual("custom-hooks", self.hooks_path(self.theirs))
        self.assertEqual("custom-hooks", self.hooks_path(self.added_theirs))

    def test_the_home_moves_to_the_trash_without_overwriting_an_earlier_entry_and_a_repeat_finds_it_gone(self):
        (self.trash / "oc-home").mkdir(parents=True)  # an entry already sits in the Trash under that name
        self.uninstall()
        self.assertFalse(self.home.exists())
        self.assertTrue((self.trash / "oc-home").is_dir(), "an earlier Trash entry of the same name was overwritten")
        self.assertEqual("ran\n", (self.trash / "oc-home 2" / "run.log").read_text())

        out = self.uninstall()  # a second uninstall finds no home left to move
        self.assertFalse((self.trash / "oc-home 3").exists())
        self.assertIn("[ABSENT] OliverCode home", out.splitlines()[-1])

    def test_off_a_mac_the_home_stays_and_no_trash_folder_is_made(self):
        self.uninstall(platform="linux")
        self.assertTrue(self.home.is_dir())
        self.assertFalse(self.trash.exists())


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
        self.assertLessEqual(set(row), {"v", "commit", "check", "code", "step", "at"})
        return row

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
    """A session check that fails open keeps the session starting, and gains one hook-crash line that names it (#1731)."""

    def setUp(self):
        self.session = load_script("scripts/hooks/session_check.py", "session_check_1731")
        gate = mock.patch.object(self.session.repo_gates, "gate_problem", return_value="")  # the CI clone has no core.hooksPath
        gate.start()
        self.addCleanup(gate.stop)
        self.log = temp_dir(self) / "failures.log"
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_FAILURE_LOG": str(self.log)})
        patch.start()
        self.addCleanup(patch.stop)

    def lines(self) -> list[list[str]]:
        return [line.split("\t") for line in self.log.read_text().splitlines()]

    def test_a_check_that_raises_is_named_and_the_rest_of_the_session_still_runs(self):
        def aggregate():
            return self.session.notes(REPO_ROOT, self.log.parent)

        aggregate_mocks = (mock.patch.object(self.session.repo_gates, "has_gates", return_value=True),
                           mock.patch.object(self.session.failure_log, "headless", return_value=True),
                           mock.patch.object(self.session, "gh_notes", return_value=["held"]),
                           mock.patch.object(self.session, "checkout_notes", return_value=[]))
        cases = (
            ("rule link check", (Path, "is_symlink"), aggregate, ["held"], aggregate_mocks),
            ("commit gate check", (self.session.repo_gates, "gate_problem"), aggregate, ["held"], aggregate_mocks),
            ("rate-limit note", (self.session.gh_budget, "refusal"), self.session.gh_notes, [], ()),
            ("install check", (cmd_install, "install_is_behind"), lambda: self.session.install_notes(self.log.parent), [],
             (mock.patch.object(self.session.failure_log, "headless", return_value=False),)),
        )
        boom = mock.Mock(side_effect=RuntimeError("boom"))
        for check, target, call, expected, extra in cases:
            self.log.unlink(missing_ok=True)
            with self.subTest(check), mock.patch.object(*target, boom), mock.patch("sys.stderr", new_callable=io.StringIO), contextlib.ExitStack() as stack:
                for patch in extra:
                    stack.enter_context(patch)
                self.assertEqual(expected, call())
                self.assertEqual([f"session_check: {check}: RuntimeError('boom')"], [row[3] for row in self.lines()])

    def test_a_failure_log_that_cannot_be_written_still_lets_the_check_fail_open(self):
        self.log.mkdir()
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.session.failed_open("session_check", ValueError("boom"))
        self.assertIn("session_check failed open: ValueError: boom", err.getvalue())

    def test_an_error_outside_each_check_still_starts_the_session_and_is_recorded(self):
        done = run_hook(REPO_ROOT / "scripts" / "hooks" / "session_check.py", "[]", raw=True)  # a list has no .get
        self.assertEqual((0, ""), (done.returncode, done.stdout))
        self.assertEqual(["hook-crash"], [row[2] for row in self.lines()])


class _CachesCheckout:
    """A CheckoutHomeCase subclass whose tests share one scratch checkout, built for the class
    and copied in per test, rather than running `git init` again for each one."""

    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix=f"olivercode-checkout-{cls.__name__}-"))
        cls.addClassCleanup(shutil.rmtree, root, ignore_errors=True)
        cls._template = root / "checkout"
        cls.__new__(cls)._make_checkout(cls._template)  # a bare instance: needs no self

    def _copy_template(self, *_a, **_kw):
        return shutil.copytree(self._template, self.tmp / "checkout", symlinks=True)

    def setUp(self):
        with mock.patch.object(self, "_make_checkout", self._copy_template):
            super().setUp()


class TestInstall(_CachesCheckout, CheckoutHomeCase):
    """`install` activates a checkout. Its one hard property: never destroy rules
    the operator already had -- that file is often their whole accumulated ruleset."""

    def _install(self, root=None):
        return quiet(cmd_install.command_install, root or self.root)

    def test_an_existing_target_is_always_backed_up_not_destroyed_except_installs_own_dangling_link(self):
        old = str(self.tmp / "old" / "OliverCode" / "CLAUDE.md")
        fork = self.tmp / "fork"
        (fork / "docs").mkdir(parents=True)
        (fork / "CLAUDE.md").write_text("fork rules")

        def real_file(claude_dir):
            (claude_dir / "CLAUDE.md").write_text("my existing rules\n")

        def own_dangling_recorded(claude_dir):  # the checkout moved; install's own link is healed in place, with no backup
            (claude_dir / "CLAUDE.md").symlink_to(old)
            cmd_install._write_record(claude_dir, {"CLAUDE.md": old})

        def unmounted_no_record(claude_dir):  # dangles because a drive is not mounted; never destroyed on a guess
            (claude_dir / "CLAUDE.md").symlink_to("/Volumes/Ext/dotfiles/CLAUDE.md")

        def mismatched_record(claude_dir):  # the record names a path the link does not: never trusted blindly
            cmd_install._write_record(claude_dir, {"CLAUDE.md": "/somewhere/else/CLAUDE.md"})
            (claude_dir / "CLAUDE.md").symlink_to(old)

        def live_link_elsewhere(claude_dir):
            (claude_dir / "CLAUDE.md").symlink_to(fork / "CLAUDE.md")

        cases = (
            ("a real file", real_file, "backed-up"),
            ("its own dangling link, recorded, after the checkout moved", own_dangling_recorded, "relinked"),
            ("a dangling link to an unmounted drive, no record", unmounted_no_record, "backed-up"),
            ("a dangling link whose record names a different path", mismatched_record, "backed-up"),
            ("a live link into another checkout", live_link_elsewhere, "backed-up"),
        )
        for name, setup, status in cases:
            with self.subTest(name):
                shutil.rmtree(self.tmp / ".claude", ignore_errors=True)
                claude_dir = self._claude()
                setup(claude_dir)
                before = os.readlink(claude_dir / "CLAUDE.md") if (claude_dir / "CLAUDE.md").is_symlink() else (claude_dir / "CLAUDE.md").read_text()
                self.assertEqual(cmd_install.command_install(self.root), 0)
                backup = claude_dir / "CLAUDE.md.pre-olivercode"
                self.assertEqual(status == "backed-up", backup.is_file() or backup.is_symlink())
                if status == "backed-up":
                    after = os.readlink(backup) if backup.is_symlink() else backup.read_text()
                    self.assertEqual(before, after)
                self.assertEqual((claude_dir / "CLAUDE.md").resolve(), (self.root / "CLAUDE.md").resolve())
                # a second install on the same unchanged state never adds a second backup
                self.assertEqual(cmd_install.command_install(self.root), 0)
                self.assertEqual([backup] if status == "backed-up" else [], list(claude_dir.glob("CLAUDE.md.pre-olivercode*")))
        work = self.tmp / "repos" / "_work"  # install's work folder: made inside this test's temp folder, never the shared repo root
        self.assertTrue(work.is_dir())

    def test_the_reader_definition_is_linked_a_users_own_file_stays_and_uninstall_removes_only_the_link(self):
        source = self.root / "core" / "agents" / "audit-reader.md"
        source.parent.mkdir(parents=True)
        source.write_text("reader")
        claude_dir = self._claude()
        self.assertEqual(cmd_install.command_install(self.root), 0)
        link = claude_dir / "agents" / "audit-reader.md"
        self.assertEqual(link.resolve(), source.resolve())
        cmd_install.command_uninstall(self.root)
        self.assertFalse(link.is_symlink())
        link.write_text("mine")
        self.assertEqual(cmd_install.command_install(self.root), 0)
        self.assertEqual("mine", link.read_text())
        cmd_install.command_uninstall(self.root)
        self.assertEqual("mine", link.read_text())

    def test_every_agent_file_lists_only_read_grep_glob_tools_and_the_role_agent_is_linked(self):
        agents = sorted((REPO_ROOT / "core" / "agents").glob("*.md"))
        self.assertTrue(agents)
        for agent in agents:  # the real files: a tools line that gains Bash or Edit fails here
            with self.subTest(agent=agent.name):
                self.assertEqual(["tools: Read, Grep, Glob"], [line for line in agent.read_text().splitlines() if line.startswith("tools:")])
        source = REPO_ROOT / "core" / "agents" / "read-roles.md"
        agents_dir = self.root / "core" / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, agents_dir / source.name)
        claude_dir = self._claude()
        self.assertEqual(cmd_install.command_install(self.root), 0)
        link = claude_dir / "agents" / source.name
        self.assertEqual(link.resolve(), (agents_dir / source.name).resolve())
        self.assertIn("tools: Read, Grep, Glob", link.read_text())

    def test_core_hooksPath_is_never_set_outside_this_checkout_or_over_the_owners_own_value(self):
        git(self.root, "config", "core.hooksPath", ".git/hooks")
        self._install(self.root)
        self.assertEqual(".git/hooks", git(self.root, "config", "--get", "core.hooksPath").stdout.strip())

        parent = scratch_repo(self.tmp / "parent")
        self._make_checkout(parent / "oc", init=False)
        self._install(parent / "oc")
        self.assertEqual("", git(parent, "config", "--get", "core.hooksPath", check=False).stdout.strip())

    def test_removes_its_own_link_to_a_skill_the_checkout_no_longer_has(self):
        skills = self.tmp / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "retired-skill").symlink_to(self.root / "skills" / "retired-skill")
        (skills / "owners-skill").symlink_to(self.tmp / "nowhere" / "retired-skill")
        self._install()
        self.assertFalse((skills / "retired-skill").is_symlink())
        self.assertTrue((skills / "owners-skill").is_symlink(), "a link into anywhere else is the owner's")

    def test_removes_2_0_0s_validate_queue_helper_and_keeps_any_other_file_there(self):
        shim = self.tmp / ".local" / "bin" / "validate-queue"
        shim.parent.mkdir(parents=True)
        shim.write_text(f'#!/bin/sh\nexec python3 {self.root.resolve() / "scripts" / "lib" / "validate_queue.py"} "$@"\n')
        self._install()
        self.assertFalse(shim.exists(), "a 2.0.0 helper naming this checkout's validate_queue.py is removed")

        shutil.rmtree(self.tmp / ".claude")
        shim.write_text("#!/bin/sh\necho not olivercode's\n")
        self._install()
        self.assertEqual("#!/bin/sh\necho not olivercode's\n", shim.read_text())


class TestUninstall(_CachesCheckout, CheckoutHomeCase):
    """`uninstall` removes what install wrote in ~/.claude and nothing of the owner's."""

    def setUp(self):
        super().setUp()
        self.claude = self._claude()
        (self.claude / "skills").mkdir()

    def _quiet(self, fn):
        return quiet(fn, self.root)[0]

    def _plist(self, label, checkout):
        agents = self.tmp / "Library" / "LaunchAgents"
        agents.mkdir(parents=True, exist_ok=True)
        path = agents / f"{label}.plist"
        path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/usr/bin/python3", str(checkout / "scripts" / "olivercode"), "x"]}))
        return path

    def _elsewhere(self):
        elsewhere = self.tmp / "elsewhere"
        (elsewhere / "their-skill").mkdir(parents=True)
        return elsewhere

    def test_a_link_hook_or_job_is_removed_only_when_it_is_installs_own(self):
        (self.claude / "settings.json").write_text(json.dumps({"model": "opus"}))
        elsewhere = self._elsewhere()
        unrecorded = "/Volumes/Ext/dotfiles/CLAUDE.md"  # a drive not mounted, no install ever recorded it
        (self.claude / "skills" / "borrowed").symlink_to(elsewhere / "their-skill")
        self.assertEqual(self._quiet(cmd_install.command_install), 0)
        skill = next(p.name for p in sorted((self.root / "skills").iterdir()) if (p / "SKILL.md").is_file())
        moved = str(self.tmp / "old" / "OliverCode" / "skills" / skill)  # the checkout moved: install recorded the old path
        (self.claude / "skills" / skill).unlink()
        (self.claude / "skills" / skill).symlink_to(moved)
        cmd_install._write_record(self.claude, {**cmd_install._read_record(self.claude), f"skills/{skill}": moved})
        (self.claude / "CLAUDE.md").unlink()
        (self.claude / "CLAUDE.md").symlink_to(unrecorded)

        self.assertEqual(self._quiet(cmd_install.command_uninstall), 0)

        self.assertFalse((self.claude / "VOICE.md").is_symlink(), "a link install wrote is removed")
        self.assertFalse((self.claude / "skills" / skill).is_symlink(), "a recorded dangling link, from a checkout that moved, is removed")
        self.assertTrue((self.claude / "CLAUDE.md").is_symlink(), "an unrecorded dangling link is kept: it may point at a drive that is not mounted")
        self.assertTrue((self.claude / "skills" / "borrowed").is_symlink(), "a link install never wrote stays")
        self.assertEqual({"model": "opus"}, json.loads((self.claude / "settings.json").read_text()))

    def test_keeps_links_and_folders_that_are_not_this_checkouts(self):
        elsewhere = self._elsewhere()
        (elsewhere / "rules.md").write_text("theirs")
        (self.claude / "skills" / "vendor-skill").mkdir(parents=True)
        (self.claude / "skills" / "their-skill").symlink_to(elsewhere / "their-skill")
        self._quiet(cmd_install.command_install)
        for name in ("CLAUDE.md", "VOICE.md", "DESIGN.md"):  # the owner re-pointed all three after install
            (self.claude / name).unlink()
            (self.claude / name).symlink_to(elsewhere / "rules.md")
        self._quiet(cmd_install.command_uninstall)
        self.assertEqual({name: (self.claude / name).resolve() for name in ("CLAUDE.md", "VOICE.md", "DESIGN.md")},
                         {name: (elsewhere / "rules.md").resolve() for name in ("CLAUDE.md", "VOICE.md", "DESIGN.md")})
        self.assertEqual((self.claude / "skills" / "their-skill").resolve(), (elsewhere / "their-skill").resolve())
        self.assertTrue((self.claude / "skills" / "vendor-skill").is_dir())

    def test_the_newest_backup_restores_and_an_older_one_is_never_destroyed(self):
        fork = self.tmp / "fork"
        fork.mkdir()
        (fork / "CLAUDE.md").write_text("fork rules")
        cases = (
            ("a plain-text backup", ["first\n"]),
            ("a link backed up into another checkout", [lambda: (self.claude / "CLAUDE.md").symlink_to(fork / "CLAUDE.md")]),
            ("two successive backups", ["first\n", "second\n"]),
        )
        for name, steps in cases:
            with self.subTest(name):
                shutil.rmtree(self.claude, ignore_errors=True)
                self.claude.mkdir()
                (self.claude / "skills").mkdir()
                for step in steps:
                    if (self.claude / "CLAUDE.md").exists() or (self.claude / "CLAUDE.md").is_symlink():
                        (self.claude / "CLAUDE.md").unlink()
                    step() if callable(step) else (self.claude / "CLAUDE.md").write_text(step)
                    self._quiet(cmd_install.command_install)
                out = quiet(cmd_install.command_uninstall, self.root)[1]
                newest = steps[-1]
                if callable(newest):
                    self.assertEqual((fork / "CLAUDE.md").resolve(), (self.claude / "CLAUDE.md").resolve())
                else:
                    self.assertEqual(newest, (self.claude / "CLAUDE.md").read_text())
                leftover = list(self.claude.glob("CLAUDE.md.pre-olivercode*"))
                if len(steps) > 1:
                    self.assertTrue(leftover, "an older backup was destroyed instead of listed")
                    self.assertIn("CLAUDE.md.pre-olivercode", out)
                else:
                    self.assertEqual(leftover, [])

    def test_a_second_uninstall_on_an_uninstalled_checkout_changes_nothing(self):
        self._quiet(cmd_install.command_install)
        self.assertEqual(self._quiet(cmd_install.command_uninstall), 0)
        tree = sorted((str(p.relative_to(self.tmp)), p.is_symlink()) for p in self.tmp.rglob("*"))
        self.assertEqual(self._quiet(cmd_install.command_uninstall), 0)
        self.assertEqual(sorted((str(p.relative_to(self.tmp)), p.is_symlink()) for p in self.tmp.rglob("*")), tree)

    def test_install_removes_a_job_of_this_checkout_the_code_does_not_define(self):
        stale = self._plist("com.olivercode.dropped-job", self.root)
        kept = self._plist(cmd_ghreplay.LABEL, self.root)
        other = self._plist("com.olivercode.other-checkout", self.tmp / "elsewhere")
        with mock.patch.object(cmd_install.launchd, "supported", return_value=True), mock.patch.dict(os.environ, {"HOME": str(self.tmp)}), \
                mock.patch.object(cmd_install.subprocess, "run") as ran:
            gone, _ = quiet(cmd_install.remove_jobs, self.root, stale_only=True)
        self.assertEqual(["com.olivercode.dropped-job"], gone)
        self.assertEqual((False, True, True), (stale.exists(), kept.exists(), other.exists()))
        self.assertEqual(["gui/%d/com.olivercode.dropped-job" % os.getuid()], [c.args[0][2] for c in ran.call_args_list])

    def test_install_leaves_a_job_of_another_live_checkout_alone(self):
        other = self.tmp / "elsewhere"
        (other / "scripts").mkdir(parents=True)
        (other / "scripts" / "olivercode").write_text("")
        theirs = self._plist(cmd_ghreplay.LABEL, other)
        with mock.patch.object(cmd_install.launchd, "supported", return_value=True), mock.patch.dict(os.environ, {"HOME": str(self.tmp)}), \
                mock.patch.object(cmd_install.subprocess, "run"):
            gone, _ = quiet(cmd_install.remove_jobs, self.root)
        self.assertNotIn(cmd_ghreplay.LABEL, gone)
        self.assertTrue(theirs.exists())

    def test_off_macos_install_prints_one_gap_line_with_each_jobs_crontab_line(self):
        with mock.patch.object(cmd_install.launchd, "supported", return_value=False):
            _, out = quiet(cmd_install._schedule_jobs)
        self.assertEqual(1, out.count("This is a gap in OliverCode"))
        self.assertNotIn("olivercode gap", out)
        self.assertEqual(len(cmd_install.launchd.install_jobs()), out.count(" >> "))

    def test_install_exits_non_zero_and_writes_no_stamp_when_a_job_or_the_config_fails(self):
        for patch, step in ((("_schedule_jobs", False), "jobs"), (("_converge_local_config", ["[FAIL] x is not a JSON object"]), "config")):
            with self.subTest(step=step):
                claude = self.tmp / f".claude-{step}"
                claude.mkdir()
                code, _ = run_install(claude, **{patch[0]: patch[1]})
                self.assertEqual(1, code)
                self.assertNotIn("stamp", json.loads((claude / cmd_install.INSTALL_RECORD).read_text()))


class RetireFleetRepo(unittest.TestCase):
    """A wrong match moves a user's repo, so only a dead folder with the 2.0 template's wording moves, whole, and every doubt leaves it."""

    def setUp(self):
        root = temp_dir(self, resolve=True)
        self.oc, self.home, self.fleet = root / "OliverCode", root / "oc-home", root / "olivercode-fleet"
        self.oc.mkdir()
        self.fleet.mkdir()
        git(self.fleet, "init", "-q")
        (self.fleet / "CLAUDE.md").write_text(f"# x agent rules\n\n{cmd_install.FLEET_WORDING} the registry.\n")
        (self.fleet / "owner-queue.jsonl").write_text('{"id": 1, "status": "open", "step": "old"}\n{"id": 2, "status": "done"}\n{"id": 3, "status": "open", "step": "two"}\n')
        self.config = root / "local.json"
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_LOCAL_CONFIG": str(self.config)})
        patch.start()
        self.addCleanup(patch.stop)
        self.config.write_text("{}")

    def retire(self, gh=None) -> str:
        found = mock.Mock(side_effect=gh) if callable(gh) else mock.Mock(return_value=gh)
        with mock.patch.object(cmd_install.gh_budget, "run", found), mock.patch("pathlib.Path.cwd", return_value=self.oc):
            return "\n".join(cmd_install._retire_fleet_repo(self.oc))

    def answer(self, code, err=""):
        return subprocess.CompletedProcess([], code, "", err)

    def test_a_dead_repo_moves_whole_with_its_open_items_once_and_a_second_run_does_nothing(self):
        for origin in (None, "https://github.com/me/gone.git"):
            with self.subTest(origin=origin):
                (self.home / "owner-queue.jsonl").unlink(missing_ok=True)
                (self.home / "owner-queue.jsonl").parent.mkdir(exist_ok=True)
                (self.home / "owner-queue.jsonl").write_text('{"id": 7, "status": "open", "step": "mine"}\n')
                if origin:
                    git(self.fleet, "remote", "add", "origin", origin)
                out = self.retire(self.answer(1, "GraphQL: Could not resolve to a repository with the name 'me/gone'."))
                (moved,) = (self.home / "backups").glob("olivercode-fleet.*")
                self.assertTrue((moved / ".git").is_dir() and (moved / "CLAUDE.md").is_file())
                self.assertIn(f"mv {moved} {self.fleet}", out)
                self.assertEqual(["mine", "old", "two"], [i["step"] for i in owner_queue.items()])
                self.assertEqual([7, 8, 9], [i["id"] for i in owner_queue.items()])
                self.assertEqual("", self.retire())
                self.assertEqual(3, len(owner_queue.items()))
                shutil.move(str(moved), str(self.fleet))  # put it back for the next origin

    def test_anything_doubtful_stays_and_says_why(self):
        live, offline = self.answer(0), self.answer(1, "error connecting to api.github.com")
        git(self.fleet, "remote", "add", "origin", "git@github.com:me/fleet.git")
        for name, why, gh in (("live", "is live on GitHub", live), ("offline", "could not be checked", offline),
                              ("signed out", "could not be checked", self.answer(4, "gh auth login"))):
            with self.subTest(name):
                self.assertIn(why, self.retire(gh))
                self.assertTrue((self.fleet / ".git").is_dir())
        git(self.fleet, "remote", "set-url", "origin", "https://example.com/me/fleet.git")
        self.assertIn("not on GitHub", self.retire(self.answer(1, "Could not resolve to a repository")))
        git(self.fleet, "remote", "remove", "origin")
        (self.fleet / "QUALITY_BASELINE.md").write_text("x")
        self.assertIn("quality baseline", self.retire())
        (self.fleet / "QUALITY_BASELINE.md").unlink()
        git(self.fleet, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        git(self.fleet, "worktree", "add", "-q", str(self.fleet.parent / "wt"))
        self.assertIn("linked worktrees", self.retire())
        git(self.fleet, "worktree", "remove", "--force", str(self.fleet.parent / "wt"))
        self.config.write_text(json.dumps({"privateRepos": {"fleet": str(self.fleet)}}))
        self.assertIn("olivercode.local.json names it", self.retire())
        self.config.write_text("{}")
        (self.fleet / "CLAUDE.md").write_text("# my own notes\n")
        self.assertIn("template's wording", self.retire())
        self.assertTrue((self.fleet / ".git").is_dir())
        self.assertFalse((self.home / "backups").exists())
        self.assertFalse((self.home / "owner-queue.jsonl").exists())

    def test_the_registry_key_finds_a_repo_beside_no_checkout_and_the_checkout_in_it_stays(self):
        other = self.fleet.parent / "elsewhere"
        self.fleet.rename(other)
        self.config.write_text(json.dumps({"fleetRegistry": str(other / "repo-profiles.json")}))
        self.assertIn("RETIRED", self.retire())
        self.assertFalse(other.exists())
        (self.home / "backups").rename(self.home / "b2")
        other.mkdir()
        git(other, "init", "-q")
        (other / "CLAUDE.md").write_text(cmd_install.FLEET_WORDING)
        self.oc = other / "OliverCode"
        self.oc.mkdir()
        self.assertIn("in use here", self.retire())
