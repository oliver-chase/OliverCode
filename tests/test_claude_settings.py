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
import claude_settings  # noqa: E402
import cli  # noqa: E402


LEGACY = "mcp__ccd_session_mgmt__archive_session"


def fake_python(folder: Path, name: str, minor: int, fails: bool = False, level: str = "final") -> Path:
    """An interpreter that reports 3.`minor` to a version probe, names the hook it fails on a load, and otherwise prints its name and the script it was given."""
    exe = folder / name
    exe.write_text(f"""#!/bin/sh
case "$*" in
*releaselevel*) echo 3 {minor} {level};;
*hook_load*) {'echo "gh_watch.py: SyntaxError: f-string"' if fails else ':'};;
*) echo "{name} $1";;
esac
""")
    exe.chmod(0o755)
    return exe


class TestSettingsMerge(unittest.TestCase):
    OWNER = {"model": "opus", "permissions": {"deny": ["Bash(rm -rf *)"]},
             "hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "~/mine.sh"}]}]}}

    def test_adds_its_hooks_and_keeps_everything_of_the_owners(self):
        merged = claude_settings.merge(self.OWNER, Path("/oc/scripts/hooks"))
        self.assertEqual((merged["model"], merged["permissions"]["deny"]), ("opus", self.OWNER["permissions"]["deny"]))
        self.assertEqual(merged["permissions"]["allow"], list(claude_settings.ALLOW))
        entries = [(event, h["command"]) for event, groups in merged["hooks"].items() for g in groups for h in g["hooks"]]
        self.assertIn("~/mine.sh", [c for _, c in entries])
        self.assertTrue(any(e == "Stop" and c.endswith('wip_save.py"') for e, c in entries))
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
        self.assertIn("Bash(olivercode clean*)", claude_settings.ALLOW)
        for rule in ("mcp__ccd_session_mgmt__set_session_title", "mcp__ccd_sidebar__set_pinned", "mcp__ccd_sidebar__move_sessions"):
            self.assertNotIn(rule, claude_settings.ALLOW)

    def test_a_saved_no_to_the_allow_rules_adds_none_and_keeps_the_owners_and_hooks(self):
        tmp = temp_dir(self, "olivercode-settings-")
        path = tmp / "settings.json"
        owner = {"permissions": {"allow": ["Bash(ls)"]}, "model": "opus"}
        path.write_text(json.dumps(owner))
        local = tmp / "local.json"
        local.write_text(json.dumps({"addAllowRules": False}))
        blank = tmp / "blank.json"
        blank.write_text("")
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(local)}):
            self.assertEqual(claude_settings.install(path), "added")
            self.assertEqual(claude_settings.install(blank), "added")
        saved = json.loads(path.read_text())
        self.assertEqual(saved["permissions"]["allow"], ["Bash(ls)"])
        self.assertEqual(saved["model"], "opus")
        self.assertTrue(saved["hooks"])
        self.assertEqual(len(claude_settings.missing_allow(path)), len(claude_settings.ALLOW))
        blank_saved = json.loads(blank.read_text())
        self.assertNotIn("permissions", blank_saved)  # the blank file gets no permissions block (#2266)
        self.assertNotIn("permissions", claude_settings.without(blank_saved, allow=claude_settings.ALLOW))  # and uninstall leaves none

    def test_uninstall_keeps_the_archive_rule_an_earlier_install_wrote(self):
        """#1703, #1945: an archive waits for the owner's yes, so install adds no rule for it and health asks for none. Install keeps the archive rule an earlier install wrote, ahead of the rules it adds, and uninstall takes out only the rules install added, so the archive rule stays."""
        self.assertNotIn(LEGACY, claude_settings.ALLOW)
        owner ={"permissions": {"allow": ["Bash(ls)", LEGACY]}, "model": "opus"}
        self.assertEqual(claude_settings.merge(owner)["permissions"]["allow"], ["Bash(ls)", LEGACY, *claude_settings.ALLOW])
        tmp = temp_dir(self, "olivercode-settings-")
        path = tmp / "settings.json"
        path.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)", LEGACY]}}))
        claude_settings.install(path, Path("/oc/scripts/hooks"))
        self.assertEqual(claude_settings.remove(path, allow=claude_settings.ALLOW), "removed")
        self.assertEqual(json.loads(path.read_text()), {"permissions": {"allow": ["Bash(ls)", LEGACY]}})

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
            for refuse in (claude_settings.install, claude_settings.remove):
                with self.subTest(refuse=refuse.__name__, bad=bad):
                    path.write_text(json.dumps(bad))
                    with self.assertRaises(ValueError):
                        refuse(path)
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

    def test_the_mod_joins_the_owners_plugin_dirs_and_uninstall_takes_out_only_it(self):
        mod, theirs = "/oc/" + claude_settings.MOD, "/theirs"
        self.path.write_text(json.dumps({"env": {claude_settings.PLUGIN_DIRS: theirs}}))
        claude_settings.install(self.path, Path("/oc/scripts/hooks"))
        claude_settings.install(self.path, Path("/oc/scripts/hooks"))
        self.assertEqual(os.pathsep.join([theirs, mod]), json.loads(self.path.read_text())["env"][claude_settings.PLUGIN_DIRS])
        claude_settings.remove(self.path, allow=claude_settings.ALLOW)
        self.assertEqual({"env": {claude_settings.PLUGIN_DIRS: theirs}}, json.loads(self.path.read_text()))

    def test_a_saved_no_to_the_status_band_leaves_the_mod_out_and_keeps_every_other_entry(self):
        # #3343: statusBand is on by default, and a saved false keeps the mod out of a re-install or update too.
        mod, theirs, local = "/oc/" + claude_settings.MOD, "/theirs", self.path.with_name("local.json")
        self.path.write_text(json.dumps({"env": {claude_settings.PLUGIN_DIRS: theirs}}))
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(local)}):
            claude_settings.install(self.path, Path("/oc/scripts/hooks"))
            self.assertEqual(os.pathsep.join([theirs, mod]), json.loads(self.path.read_text())["env"][claude_settings.PLUGIN_DIRS])
            local.write_text(json.dumps({"statusBand": False}))
            claude_settings.install(self.path, Path("/oc/scripts/hooks"))
            saved = json.loads(self.path.read_text())
            self.assertEqual(theirs, saved["env"][claude_settings.PLUGIN_DIRS])  # the mod is out, every other entry kept
            self.assertTrue(saved["hooks"])  # statusBand touches only the mod, so the managed hooks stay

    def test_repeated_backups_keep_one_copy_of_the_latest_settings(self):
        for model in ("a", "b", "c"):
            self.path.write_text(json.dumps({"model": model}))
            claude_settings._backup_settings(self.path)
        self.assertEqual([p.name for p in self.path.parent.glob("settings.json.pre-olivercode*")], ["settings.json.pre-olivercode"])
        self.assertEqual(json.loads((self.path.parent / "settings.json.pre-olivercode").read_text()), {"model": "c"})

    def test_an_owner_hook_sharing_a_group_with_oliver_codes_stays(self):
        mine = {"type": "command", "command": "~/mine.sh"}
        ours = {"type": "command", "command": 'python3 "/oc/scripts/hooks/pretool_guard.py"'}
        settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [mine, ours]}]}}
        self.assertEqual(claude_settings.without(settings),
                         {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [mine]}]}})

    def test_an_entry_of_a_checkout_with_scripts_olivercode_goes_in_either_form(self):
        root = temp_dir(self, "olivercode-other-", resolve=True)
        (root / "scripts").mkdir()
        (root / "scripts" / "olivercode").write_text("")
        new = claude_settings._command("cut_script.py", root / "scripts" / "hooks")
        old = f'python3 "{root}/scripts/hooks/cut_script.py"'
        older = f'{claude_settings._OLD_RUN} "{root}/scripts/hooks/cut_script.py"'
        settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c}]} for c in (new, old, older)]}}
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

    def test_installing_twice_leaves_one_entry_per_managed_hook(self):
        path = self.path
        hooks_dir = Path("/oc/scripts/hooks")
        old = ['python3 "/gone/olivercode/scripts/hooks/cut.py"', f'{claude_settings._OLD_RUN} "/gone/olivercode/scripts/hooks/wip_save.py"']
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c}]} for c in old]}}))
        self.assertEqual("updated", claude_settings.install(path, hooks_dir))
        self.assertEqual("already", claude_settings.install(path, hooks_dir))
        commands = [h["command"] for groups in json.loads(path.read_text())["hooks"].values() for g in groups for h in g["hooks"]]
        self.assertEqual(sorted(claude_settings._command(n, hooks_dir) for _, _, n in claude_settings.MANAGED), sorted(commands))

    def test_the_hook_command_exits_0_for_a_missing_script_and_runs_a_present_one_under_the_checked_link(self):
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
        bin_dir, link = root / "bin", root / "home" / "bin" / "python3"  # the command follows the checked link, which moves only to a release every hook loads under
        bin_dir.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(root / "home")}))
        check = lambda: cli.check_python(hooks, claude_settings.SCRIPTS, [str(bin_dir)])
        fake_python(bin_dir, "python3.13", 13)
        newest = fake_python(bin_dir, "python3.14", 14)
        fake_python(bin_dir, "python3.15", 15, level="rc")  # not a final release
        self.assertEqual(([], newest), (check(), link.resolve()))
        newest.write_text(newest.read_text().replace("*hook_load*) :;;", '*hook_load*) echo "gh_watch.py: boom";;'))
        failed = check()  # the link stays on the newest release that passes, and the failure names hook and version
        self.assertEqual(bin_dir / "python3.13", link.resolve())
        self.assertTrue(len(failed) == 1 and failed[0].startswith("gh_watch.py: boom (under Python 3.14"), failed)
        (bin_dir / "python3.13").write_text(newest.read_text())  # none passes now: the link stays on the last good one
        self.assertEqual((2, bin_dir / "python3.13"), (len(check()), link.resolve()))
        script.write_text("")  # python3.19 and .20 name no installed release, so the folders the command adds cannot answer first
        run = lambda: subprocess.run(cmd, shell=True, capture_output=True, text=True, env={**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}).stdout.strip()
        fake_python(bin_dir, "python3.19", 19)
        fake_python(bin_dir, "python3.20", 20)
        link.unlink()
        link.symlink_to(bin_dir / "python3.19")
        self.assertEqual(f"python3.19 {script}", run())
        link.unlink()
        link.symlink_to(root / "gone")  # the linked interpreter was removed: another is found for the same call
        self.assertEqual(f"python3.20 {script}", run())
        self.assertIn(f"for n in {cli.NEWEST_PYTHON_MINOR} ", cmd)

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

    def test_dead_names_a_managed_entry_whose_script_does_not_exist(self):
        """Health fails on it, and names it, without writing the instruction link."""
        from lib import cmd_health
        root = temp_dir(self, "olivercode-dead-", resolve=True)
        (root / "scripts" / "hooks").mkdir(parents=True)
        (root / "scripts" / "hooks" / "here.py").write_text("")
        (root / "scripts" / "olivercode").write_text("")
        (root / ".claude").mkdir()
        cmds = [f'python3 "{root}/scripts/hooks/{n}"' for n in ("session_check.py", "gh_watch.py")]
        path = root / ".claude" / "settings.json"
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c}]} for c in cmds]}}))
        self.assertEqual(claude_settings.dead(path), cmds)
        (root / "scripts" / "hooks" / "gh_watch.py").write_text("")
        self.assertEqual(claude_settings.dead(path), cmds[:1])
        self.assertEqual(claude_settings.dead(root / "absent.json"), [])
        with mock.patch.object(Path, "home", staticmethod(lambda: root)), mock.patch.dict(os.environ, {"HOME": str(root)}), \
                mock.patch.multiple(cmd_health, **{n: mock.Mock(return_value=[]) for n in ("_check_sleep", "_check_gh_version", "_check_remotes_resolve", "_check_branch_rules", "_check_temp_folder")}):  # live readings: power, gh, ls-remote, GitHub rules, /tmp
            out = quiet(cmd_health.command_health)[1]
        self.assertFalse((root / ".claude" / "CLAUDE.md").exists())
        self.assertRegex(out, r"do not exist.*session_check\.py")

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
                  'python3 "/oc/scripts/hooks/commit_guard.py" --extra',
                  'python3 "/old/olivercode/scripts/other/start_guard.py"',  # outside a scripts/hooks folder
                  'python3 "/old/olivercode/hooks/session_check.py"',
                  'python3 "/old/olivercode/scripts/hooks/sub/session_check.py"',
                  claude_settings._command("mine.py", Path("/home/me/bin"))]
        settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c}]} for c in owners]}}
        self.assertEqual(claude_settings.without(settings), settings)
        merged = claude_settings.merge(settings, Path("/oc/scripts/hooks"))
        commands = [h["command"] for g in merged["hooks"]["Stop"] for h in g["hooks"]]
        self.assertTrue(all(c in commands for c in owners))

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
