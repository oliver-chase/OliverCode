"""The Claude Code settings that the hooks install: the merge, and the removal that gives the owner's settings back."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, quiet, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import claude_settings  # noqa: E402


LEGACY = "mcp__ccd_session_mgmt__archive_session"


class TestSettingsMerge(unittest.TestCase):
    OWNER = {"model": "opus", "permissions": {"deny": ["Bash(rm -rf *)"]},
             "hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "~/mine.sh"}]}]}}

    def test_adds_its_hooks_and_keeps_everything_of_the_owners(self):
        merged = claude_settings.merge(self.OWNER, Path("/oc/scripts/hooks"))
        self.assertEqual((merged["model"], merged["permissions"]["deny"]), ("opus", self.OWNER["permissions"]["deny"]))
        self.assertEqual(merged["permissions"]["allow"], list(claude_settings.ALLOW))
        entries = [(event, h["command"]) for event, groups in merged["hooks"].items() for g in groups for h in g["hooks"]]
        self.assertIn("~/mine.sh", [c for _, c in entries])
        for event, _, script in claude_settings.MANAGED:
            self.assertEqual(sum(e == event and script in c for e, c in entries), 1, (event, script))

    def test_allow_entries_keep_the_owners_and_health_names_a_missing_one(self):
        owner = {"permissions": {"allow": ["Bash(ls)", claude_settings.ALLOW[0]]}}
        allow = claude_settings.merge(owner)["permissions"]["allow"]
        self.assertEqual(allow, ["Bash(ls)", *claude_settings.ALLOW])
        path = temp_dir(self, "olivercode-settings-") / "settings.json"
        path.write_text(json.dumps(owner))
        self.assertEqual(claude_settings.missing_allow(path), list(claude_settings.ALLOW[1:]))
        claude_settings.install(path)
        self.assertEqual(claude_settings.missing_allow(path), [])
        for rule in ("mcp__ccd_session__start_session", "mcp__ccd_session_mgmt__send_message", "mcp__ccd_session_mgmt__detach_session", "mcp__ccd_session_mgmt__stop_session", "Bash(olivercode clean*)"):
            self.assertIn(rule, claude_settings.ALLOW)
        for rule in ("mcp__ccd_session_mgmt__set_session_title", "mcp__ccd_sidebar__set_pinned", "mcp__ccd_sidebar__move_sessions"):
            self.assertNotIn(rule, claude_settings.ALLOW)

    def test_a_saved_no_to_the_allow_rules_adds_none_and_keeps_the_owners_and_hooks(self):
        tmp = temp_dir(self, "olivercode-settings-")
        path = tmp / "settings.json"
        owner = {"permissions": {"allow": ["Bash(ls)"]}, "model": "opus"}
        path.write_text(json.dumps(owner))
        local = tmp / "local.json"
        local.write_text(json.dumps({"addAllowRules": False}))
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(local)}):
            self.assertEqual(claude_settings.install(path), "added")
        saved = json.loads(path.read_text())
        self.assertEqual(saved["permissions"]["allow"], ["Bash(ls)"])
        self.assertEqual(saved["model"], "opus")
        self.assertTrue(saved["hooks"])
        self.assertEqual(len(claude_settings.missing_allow(path)), len(claude_settings.ALLOW))

    def test_a_new_install_pre_approves_no_archive_and_health_asks_for_none(self):
        """#1703: an archive waits for the owner's yes, so install adds no rule for it and health does not ask for one."""
        self.assertNotIn(LEGACY, claude_settings.ALLOW)
        merged = claude_settings.merge({"permissions": {"allow": ["Bash(ls)"]}})
        self.assertNotIn(LEGACY, merged["permissions"]["allow"])
        path = temp_dir(self, "olivercode-settings-") / "settings.json"
        path.write_text(json.dumps({}))
        claude_settings.install(path)
        self.assertNotIn(LEGACY, json.loads(path.read_text())["permissions"]["allow"])
        self.assertNotIn(LEGACY, claude_settings.missing_allow(path))

    def test_an_earlier_install_keeps_the_archive_rule_and_every_other_rule(self):
        """#1703: install leaves a rule an earlier install wrote, and still adds the rules it is owed."""
        owner = {"permissions": {"allow": ["Bash(ls)", LEGACY]}, "model": "opus"}
        merged = claude_settings.merge(owner)
        self.assertEqual(merged["permissions"]["allow"], ["Bash(ls)", LEGACY, *claude_settings.ALLOW])
        self.assertEqual(merged["model"], "opus")

    def test_uninstall_keeps_the_archive_rule_an_earlier_install_wrote(self):
        """#1703, #1945: uninstall takes out only the rules install added, so the archive rule an earlier install wrote stays."""
        tmp = temp_dir(self, "olivercode-settings-")
        path = tmp / "settings.json"
        path.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)", LEGACY]}}))
        claude_settings.install(path, Path("/oc/scripts/hooks"))
        self.assertEqual(claude_settings.remove(path, allow=claude_settings.ALLOW), "removed")
        self.assertEqual(json.loads(path.read_text()), {"permissions": {"allow": ["Bash(ls)", LEGACY]}})

    def test_show_allow_names_each_rule_with_what_it_permits(self):
        path = temp_dir(self, "olivercode-settings-") / "settings.json"
        path.write_text(json.dumps({"permissions": {"allow": [claude_settings.ALLOW[0]]}}))
        lines = claude_settings.allow_lines(path)
        self.assertEqual(len(lines), len(claude_settings.ALLOW))
        self.assertIn("[PRESENT]", lines[0])
        self.assertTrue(all("[WILL ADD]" in line for line in lines[1:]))
        self.assertEqual(set(claude_settings.ALLOW_WHY), set(claude_settings.ALLOW))
        path.write_text("{}")
        self.assertTrue(all("[WILL ADD]" in line for line in claude_settings.allow_lines(path)))

    def test_reinstalling_or_moving_the_checkout_never_duplicates(self):
        once = claude_settings.merge(self.OWNER, Path("/old/place/scripts/hooks"))
        moved = claude_settings.merge(once, Path("/new/place/scripts/hooks"))
        commands = [h["command"] for groups in moved["hooks"].values() for g in groups for h in g["hooks"]]
        self.assertFalse([c for c in commands if "/old/place/" in c])
        self.assertEqual(claude_settings.merge(moved, Path("/new/place/scripts/hooks")), moved)

    def test_a_settings_shape_the_merge_would_guess_at_is_refused_and_left_alone(self):
        tmp = temp_dir(self, "olivercode-settings-")
        path = tmp / "settings.json"
        for bad in ({"hooks": None}, {"hooks": []}, {"hooks": {"Stop": ["a string"]}}, ["not", "an", "object"]):
            path.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                claude_settings.install(path)
            self.assertEqual(json.loads(path.read_text()), bad)

    def test_read_gives_an_empty_object_for_an_absent_or_blank_file_and_refuses_a_bad_one(self):
        tmp = temp_dir(self, "olivercode-settings-")
        path = tmp / "settings.json"
        self.assertEqual(claude_settings._read(path), {})
        path.write_text(" \n")
        self.assertEqual(claude_settings._read(path), {})
        path.write_text('{"model": "opus"}')
        self.assertEqual(claude_settings._read(path), {"model": "opus"})
        for bad in ("{not json", '["a list"]', '{"hooks": []}'):
            path.write_text(bad)
            with self.assertRaises(ValueError):
                claude_settings._read(path)

    def test_auto_memory_is_false_only_where_the_checkout_keeps_its_memory_and_the_owner_set_no_value(self):
        # #1686: a checkout with .claude-optimization/memory turns Claude Code's auto memory off unless the owner set it.
        root = temp_dir(self, "olivercode-automemory-")
        hooks = root / "oc" / "scripts" / "hooks"
        with_memory = {"model": "opus"}
        self.assertNotIn(claude_settings.AUTO_MEMORY, claude_settings.merge(with_memory, hooks, auto_memory=True))
        (root / "oc" / ".claude-optimization" / "memory").mkdir(parents=True)
        self.assertIs(False, claude_settings.merge(with_memory, hooks, auto_memory=True)[claude_settings.AUTO_MEMORY])
        self.assertNotIn(claude_settings.AUTO_MEMORY, claude_settings.merge(with_memory, hooks, auto_memory=False))
        for owner_value in (True, False):
            kept = claude_settings.merge({claude_settings.AUTO_MEMORY: owner_value}, hooks, auto_memory=True)
            self.assertIs(owner_value, kept[claude_settings.AUTO_MEMORY])


class TestSettingsRemove(unittest.TestCase):
    OWNER = TestSettingsMerge.OWNER

    def setUp(self):
        tmp = temp_dir(self, "olivercode-settings-")
        self.path = tmp / "settings.json"

    def test_install_then_remove_gives_back_the_owners_settings(self):
        self.path.write_text(json.dumps(self.OWNER))
        claude_settings.install(self.path, Path("/oc/scripts/hooks"))
        self.assertEqual(claude_settings.remove(self.path, allow=claude_settings.ALLOW), "removed")
        self.assertEqual(json.loads(self.path.read_text()), self.OWNER)

    def test_an_owner_hook_sharing_a_group_with_oliver_codes_stays(self):
        mine = {"type": "command", "command": "~/mine.sh"}
        ours = {"type": "command", "command": 'python3 "/oc/scripts/hooks/pretool_guard.py"'}
        settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [mine, ours]}]}}
        self.assertEqual(claude_settings.without(settings),
                         {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [mine]}]}})

    def test_install_removes_entries_for_scripts_the_version_no_longer_ships(self):
        names = ("start_guard.py", "ask_guard.py", "context_guard.py", "never_heard_of_it.py")
        gone = [{"type": "command", "command": f'python3 "/old/olivercode/scripts/hooks/{n}"'} for n in names]
        mine = {"type": "command", "command": "~/mine.sh"}
        settings = {"hooks": {"PreToolUse": [{"hooks": gone}, {"matcher": "Bash", "hooks": [mine]}]}}
        merged = claude_settings.merge(settings, Path("/oc/scripts/hooks"))
        commands = [h["command"] for groups in merged["hooks"].values() for g in groups for h in g["hooks"]]
        for name in names:
            self.assertFalse(any(name in c for c in commands), name)
        self.assertIn("~/mine.sh", commands)

    def test_an_entry_of_a_checkout_with_scripts_olivercode_goes_in_either_form(self):
        root = temp_dir(self, "olivercode-other-", resolve=True)
        (root / "scripts").mkdir()
        (root / "scripts" / "olivercode").write_text("")
        new = claude_settings._command("cut_script.py", root / "scripts" / "hooks")
        old = f'python3 "{root}/scripts/hooks/cut_script.py"'
        settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c}]} for c in (new, old)]}}
        merged = claude_settings.merge(settings, Path("/oc/scripts/hooks"))
        commands = [h["command"] for groups in merged["hooks"].values() for g in groups for h in g["hooks"]]
        self.assertFalse(any("cut_script" in c for c in commands))

    def test_an_entry_from_an_existing_checkout_without_scripts_olivercode_is_kept(self):
        root = temp_dir(self, "olivercode-theirs-", resolve=True)
        (root / "scripts" / "hooks").mkdir(parents=True)
        theirs = [claude_settings._command("session_check.py", root / "scripts" / "hooks"),
                  f'python3 "{root}/scripts/hooks/their_hook.py"']
        settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c} for c in theirs]}]}}
        merged = claude_settings.merge(settings, Path("/oc/scripts/hooks"))
        commands = [h["command"] for groups in merged["hooks"].values() for g in groups for h in g["hooks"]]
        for c in theirs:
            self.assertIn(c, commands)

    def test_a_script_outside_a_scripts_hooks_folder_is_never_removed(self):
        mine = [{"type": "command", "command": c} for c in (
            'python3 "/old/olivercode/scripts/other/start_guard.py"',
            'python3 "/old/olivercode/hooks/session_check.py"',
            'python3 "/old/olivercode/scripts/hooks/sub/session_check.py"',
            claude_settings._command("mine.py", Path("/home/me/bin")))]
        merged = claude_settings.merge({"hooks": {"Stop": [{"hooks": mine}]}}, Path("/oc/scripts/hooks"))
        commands = [h["command"] for groups in merged["hooks"].values() for g in groups for h in g["hooks"]]
        for h in mine:
            self.assertIn(h["command"], commands)

    def test_installing_twice_leaves_one_entry_per_managed_hook(self):
        path = self.path
        hooks_dir = Path("/oc/scripts/hooks")
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": 'python3 "/gone/olivercode/scripts/hooks/cut.py"'}]}]}}))
        self.assertEqual("updated", claude_settings.install(path, hooks_dir))
        self.assertEqual("already", claude_settings.install(path, hooks_dir))
        commands = [h["command"] for groups in json.loads(path.read_text())["hooks"].values() for g in groups for h in g["hooks"]]
        self.assertEqual(sorted(claude_settings._command(n, hooks_dir) for _, _, n in claude_settings.MANAGED), sorted(commands))
        removed = {"lesson_capture.py", "owner_decision_capture.py", "error_paste.py", "denial_watch.py"}  # #1275
        self.assertFalse(removed & {n for _, _, n in claude_settings.MANAGED})

    def test_a_missing_script_exits_0_silently_and_a_present_one_runs_as_before(self):
        root = temp_dir(self, "olivercode-failopen-", resolve=True)
        hooks = root / "dir with space" / "scripts" / "hooks"
        hooks.mkdir(parents=True)
        script = hooks / "gh_watch.py"
        script.write_text("import sys\nprint('got ' + sys.stdin.read())\nsys.exit(3)\n")
        cmd = claude_settings._command("gh_watch.py", hooks)
        run = lambda: subprocess.run(cmd, shell=True, input="hello", capture_output=True, text=True)
        ran = run()
        self.assertEqual((3, "got hello\n"), (ran.returncode, ran.stdout))
        script.unlink()
        gone = run()
        self.assertEqual((0, "", ""), (gone.returncode, gone.stdout, gone.stderr))

    def test_install_runs_the_gh_watch_for_failed_shell_calls_too(self):
        hooks_dir = Path("/oc/scripts/hooks")
        claude_settings.install(self.path, hooks_dir)
        settings = json.loads(self.path.read_text())
        (group,) = settings["hooks"]["PostToolUseFailure"]
        self.assertEqual("Bash", group["matcher"])
        self.assertEqual([claude_settings._command("gh_watch.py", hooks_dir)], [h["command"] for h in group["hooks"]])
        del settings["hooks"]["PostToolUseFailure"]
        self.path.write_text(json.dumps(settings))
        self.assertEqual(["gh_watch.py"], claude_settings.missing(self.path, hooks_dir))

    def test_an_old_form_entry_is_recognised_and_replaced_not_duplicated(self):
        hooks = Path("/oc/scripts/hooks")
        old = {"type": "command", "command": 'python3 "/oc/scripts/hooks/gh_watch.py"'}
        merged = claude_settings.merge({"hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [old]}]}}, hooks)
        commands = [h["command"] for g in merged["hooks"]["PostToolUse"] for h in g["hooks"]]
        self.assertEqual([claude_settings._command("gh_watch.py", hooks)], commands)
        self.assertIn("gh_watch.py", claude_settings.missing(Path("/nowhere.json"), hooks))
        settings = temp_dir(self, "olivercode-merged-") / "settings.json"
        settings.write_text(json.dumps(merged))
        self.assertEqual([], claude_settings.missing(settings, hooks))
        self.assertEqual(claude_settings.without(merged).get("hooks"), None)

    def test_dead_names_a_new_form_entry_and_health_reports_it_without_the_instruction_link(self):
        from lib import cmd_health
        home = temp_dir(self, "olivercode-deadhome-", resolve=True)
        (home / ".claude").mkdir()
        (home / "scripts").mkdir()
        (home / "scripts" / "olivercode").write_text("")
        cmd = claude_settings._command("session_check.py", home / "scripts" / "hooks")
        (home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]}}))
        self.assertEqual([cmd], claude_settings.dead(home / ".claude" / "settings.json"))
        with mock.patch.object(Path, "home", staticmethod(lambda: home)), mock.patch.dict(os.environ, {"HOME": str(home)}):
            out = quiet(cmd_health.command_health)[1]
        self.assertFalse((home / ".claude" / "CLAUDE.md").exists())
        self.assertRegex(out, r"\[FAIL\].*do not exist.*session_check\.py")

    def test_dead_names_a_managed_entry_whose_script_does_not_exist(self):
        root = temp_dir(self, "olivercode-dead-", resolve=True)
        (root / "scripts" / "hooks").mkdir(parents=True)
        (root / "scripts" / "hooks" / "here.py").write_text("")
        (root / "scripts" / "olivercode").write_text("")
        cmds = [f'python3 "{root}/scripts/hooks/{n}"' for n in ("session_check.py", "gh_watch.py")]
        path = root / "settings.json"
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c}]} for c in cmds]}}))
        self.assertEqual(claude_settings.dead(path), cmds)
        (root / "scripts" / "hooks" / "gh_watch.py").write_text("")
        self.assertEqual(claude_settings.dead(path), cmds[:1])
        self.assertEqual(claude_settings.dead(root / "absent.json"), [])

    def test_install_drops_an_entry_whose_script_is_gone_and_keeps_the_rest(self):
        hooks_dir = temp_dir(self, "olivercode-hooksdir-", resolve=True) / "scripts" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "still_here.py").write_text("")
        gone = {"type": "command", "command": f'python3 "{hooks_dir}/gone.py"'}
        other = temp_dir(self, "someone-elses-project-", resolve=True)  # exists and holds no scripts/olivercode
        lost = {"type": "command", "command": 'python3 "/no/such/checkout/scripts/hooks/gone.py"'}  # its checkout is gone from disk
        kept = [{"type": "command", "command": c} for c in (
            f'python3 "{hooks_dir}/still_here.py"',  # an unmanaged script of this checkout
            f'python3 "{other}/scripts/hooks/gone.py"',  # another project's folder
            f'python3 "{hooks_dir}/gone.py" --flag',  # not the form install writes
            "~/mine.sh")]
        settings = {"hooks": {"PostToolUse": [{"hooks": [gone]}, {"matcher": "Bash", "hooks": [gone, lost, *kept]}]}}
        merged = claude_settings.merge(settings, hooks_dir)
        commands = [h["command"] for groups in merged["hooks"].values() for g in groups for h in g["hooks"]]
        self.assertNotIn(gone["command"], commands)
        self.assertNotIn(lost["command"], commands)  # under a checkout that no longer exists it can only fail, so it goes
        self.assertNotIn(kept[0]["command"], commands)  # the script exists but this version does not manage it, so it goes
        kept = kept[1:]
        self.assertTrue(all(h["command"] in commands for h in kept))
        self.assertEqual(merged["hooks"]["PostToolUse"][0], {"matcher": "Bash", "hooks": kept})

    def test_a_file_with_none_of_oliver_codes_hooks_is_not_rewritten(self):
        text = '{"model":"opus","hooks":{}}'
        self.path.write_text(text)
        self.assertEqual(claude_settings.remove(self.path), "absent")
        self.assertEqual(self.path.read_text(), text)
        self.assertEqual(claude_settings.remove(self.path.with_name("missing.json")), "absent")

    def test_an_owner_hook_that_runs_a_script_of_the_same_name_is_never_touched(self):
        owners = ["python3 ~/work/myrepo/scripts/hooks/session_check.py",
                  "/opt/x/scripts/hooks/my_commit_guard.py --strict",
                  "bash -c 'log; python3 /oc/scripts/hooks/early-stop-guard.py'",
                  'python3 "/oc/scripts/hooks/commit_guard.py" --extra']
        settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c}]} for c in owners]}}
        self.assertEqual(claude_settings.without(settings), settings)
        merged = claude_settings.merge(settings, Path("/oc/scripts/hooks"))
        commands = [h["command"] for g in merged["hooks"]["Stop"] for h in g["hooks"]]
        self.assertTrue(all(c in commands for c in owners))

    def test_a_moved_checkouts_entries_are_still_recognised(self):
        settings = claude_settings.merge({}, Path("/old place/scripts/hooks"))
        self.assertEqual(claude_settings.without(settings, allow=claude_settings.ALLOW), {})

    def test_a_symlinked_private_settings_file_stays_a_private_link(self):
        real = self.path.with_name("dotfiles-settings.json")
        real.write_text(json.dumps(self.OWNER))
        real.chmod(0o600)
        self.path.symlink_to(real)
        claude_settings.install(self.path, Path("/oc/scripts/hooks"))
        self.assertTrue(self.path.is_symlink(), "install replaced the link with a plain file")
        self.assertEqual(oct(real.stat().st_mode & 0o777), oct(0o600))
        self.assertEqual(claude_settings.remove(self.path, allow=claude_settings.ALLOW), "removed")
        self.assertTrue(self.path.is_symlink(), "remove replaced the link with a plain file")
        self.assertEqual(oct(real.stat().st_mode & 0o777), oct(0o600))
        self.assertEqual(json.loads(real.read_text()), self.OWNER)

    def test_uninstall_takes_out_the_auto_memory_value_install_set_and_keeps_the_owners(self):
        # #1686: only a false that install added (auto_memory=True) goes; a value the owner set stays.
        self.path.write_text(json.dumps({**self.OWNER, claude_settings.AUTO_MEMORY: False}))
        self.assertEqual(claude_settings.remove(self.path, auto_memory=True), "removed")
        self.assertEqual(json.loads(self.path.read_text()), self.OWNER)
        self.path.write_text(json.dumps({**self.OWNER, claude_settings.AUTO_MEMORY: True}))
        claude_settings.remove(self.path, auto_memory=True)
        self.assertIs(True, json.loads(self.path.read_text())[claude_settings.AUTO_MEMORY])
        self.path.write_text(json.dumps({**self.OWNER, claude_settings.AUTO_MEMORY: False}))
        claude_settings.remove(self.path, auto_memory=False)  # no record says install added it, so the owner's false stays
        self.assertIs(False, json.loads(self.path.read_text())[claude_settings.AUTO_MEMORY])

    def test_a_file_only_oliver_code_filled_is_deleted_unless_it_is_a_link(self):
        claude_settings.install(self.path, Path("/oc/scripts/hooks"))
        self.assertEqual(claude_settings.remove(self.path, allow=claude_settings.ALLOW), "deleted")
        self.assertFalse(self.path.exists())
        real = self.path.with_name("dotfiles-settings.json")
        self.path.symlink_to(real)
        claude_settings.install(self.path, Path("/oc/scripts/hooks"))
        self.assertEqual(claude_settings.remove(self.path, allow=claude_settings.ALLOW), "removed")
        self.assertEqual(json.loads(real.read_text()), {})

    def test_a_settings_shape_it_would_guess_at_is_refused_and_left_alone(self):
        for bad in ({"hooks": None}, {"hooks": {"Stop": ["a string"]}}, ["not", "an", "object"]):
            self.path.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                claude_settings.remove(self.path)
            self.assertEqual(json.loads(self.path.read_text()), bad)
