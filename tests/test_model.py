"""The model-call layer: scripts/lib/model.py runs Claude Code headless."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from _support import git, scratch_repo, temp_dir

from lib import model  # noqa: E402

REPLY = json.dumps({"result": "ok", "session_id": "abc", "total_cost_usd": 0.0123,
                    "usage": {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50}})


class TestRunCli(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_PROJECT_SETTINGS": "0"}))

    def call(self, stdout=REPLY, code=0, prompt="task", **kw):
        ran = mock.Mock(returncode=code, stdout=stdout, stderr="")
        self.sent = None

        def fake(argv, **k):
            self.sent = k["stdin"].read()
            return ran
        with mock.patch("shutil.which", return_value="/bin/claude"), mock.patch.object(model.run_scope, "run", side_effect=fake) as run, \
                mock.patch.object(model.run_scope, "make_folder", return_value=str(self.home / "run")):
            out = model.run_cli(prompt, kw.pop("cwd", str(self.home)), **kw)
        return run, out

    def test_the_reply_session_and_tokens_come_back_in_the_result(self):
        _, out = self.call()
        self.assertEqual(("ok", "abc", 57, 0), (out["text"], out["session_id"], out["tokens"], out["code"]))
        self.assertEqual({"input": 3, "output": 4, "cache_read": 100, "cache_write": 50}, out["usage"])
        self.assertEqual(0.0123, out["cost_usd"])
        self.assertIsNone(out["structured"])
        big = "x" * 2_000_000  # over ARG_MAX: the whole prompt reaches the input and no argument holds it (#3655)
        run, _ = self.call(prompt=big)
        self.assertEqual(big, self.sent)
        self.assertFalse([a for a in run.call_args[0][0] if len(a) > 100_000])
        _, out = self.call(json.dumps({"structured_output": {"verdict": "pass"}}), schema={"type": "object"})
        self.assertEqual({"verdict": "pass"}, out["structured"])

    def test_no_api_key_is_read_or_passed(self):
        self.enterContext(mock.patch.object(model, "claude_dir", return_value=self.home))
        owner = {"ANTHROPIC_API_KEY": "x", "ANTHROPIC_AUTH_TOKEN": "y", "GH_TOKEN": "owner", "GITHUB_TOKEN": "owner"}
        for saved, held in ((None, "no-builder-token"), ("limited\n", "limited")):
            if saved:
                (self.home / model.TOKEN_FILE).write_text(saved)
            with mock.patch.dict(os.environ, owner):
                run, _ = self.call()
            env, argv = run.call_args_list[0][1]["env"], run.call_args_list[0][0][0]
            self.assertFalse({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GITHUB_TOKEN"} & set(env))
            self.assertEqual(held, env["GH_TOKEN"])
            self.assertEqual(["claude", "-p", "--output-format"], argv[argv.index("claude"):][:3])
            self.assertNotIn("task", argv)
            self.assertEqual("task", self.sent)
            fence = json.loads(argv[argv.index("--settings") + 1])
            self.assertEqual((True, True, False), (fence["sandbox"]["enabled"], fence["sandbox"]["failIfUnavailable"], fence["sandbox"]["allowUnsandboxedCommands"]))
            self.assertTrue(fence["permissions"]["blockWritesOutsideWorkingDirectories"])
            self.assertIn("Read(~/.ssh/**)", fence["permissions"]["deny"])

    def test_a_linked_worktree_may_write_its_git_folder_and_the_main_repos_objects_and_refs_but_not_hooks_or_config(self):
        main = scratch_repo(self.home / "main")
        git(main, "commit", "-q", "--allow-empty", "-m", "x")
        os.rename(main / ".git", main / ".git.nosync")  # the layout of a repo in a synced folder: .git is a link to .git.nosync
        os.symlink(".git.nosync", main / ".git")
        work = self.home / "work"
        git(main, "worktree", "add", "-q", "-b", "story/1", str(work))
        fence = lambda folder: json.loads(self.argv(cwd=folder)[self.argv(cwd=folder).index("--settings") + 1])["sandbox"]
        allowed = fence(str(work))["filesystem"]["allowWrite"]
        common = (main / ".git.nosync").resolve()
        self.assertIn(str(common / "objects"), allowed)
        self.assertIn(str(common / "refs"), allowed)
        self.assertFalse({str(common / "hooks"), str(common / "config"), str(common)} & set(allowed))
        self.assertEqual([str((self.home / "run").resolve())], fence(str(main))["filesystem"]["allowWrite"])  # a main checkout gets the call's temp folder and nothing else (#2933)
        self.assertIn(str((self.home / "run").resolve()), allowed)
        self.assertEqual(str((self.home / "run").resolve()), self.call(cwd=str(work))[0].call_args.kwargs["folder"])  # the run uses that folder, so tempfile never falls back to the worktree
        own = (main / ".git").resolve() / "worktrees" / "work"
        (own / "commondir").write_text(str(self.home / "elsewhere"))  # no longer own/../.., the normal layout worktree_writes trusts
        self.assertEqual([], model.worktree_writes(str(work)))  # an altered pointer grants the worktree no write at all

    def argv(self, **kw):
        return self.call(**kw)[0].call_args_list[0][0][0]

    def test_each_flag_reaches_the_command_and_the_default_tools_load(self):
        rows = (
            ({"resume": "abc"}, "--resume", "abc"),
            ({"system": "be brief"}, "--append-system-prompt", "be brief"),
            ({"model": "m-1"}, "--model", "m-1"),
            ({"schema": {"type": "object"}}, "--json-schema", '{"type": "object"}'),
            ({"allowed_tools": "Bash"}, "--allowedTools", "Bash"),
            ({}, "--mcp-config", '{"mcpServers":{}}'),
            ({}, "--allowedTools", "Read,Edit,Write,Bash,Grep,Glob"),
            ({"allowed_tools": "Read,Grep,Glob"}, "--tools", "Read,Grep,Glob"),
            ({"allowed_tools": "Read,Grep,Glob"}, "--allowedTools", "Read,Grep,Glob"),
        )
        for kw, flag, value in rows:
            with self.subTest(flag=flag, value=value):
                argv = self.argv(**kw)
                self.assertEqual(value, argv[argv.index(flag) + 1])
        self.assertIn("--strict-mcp-config", self.argv())
        argv = self.argv(allowed_tools="")
        self.assertNotIn("--tools", argv)
        self.assertNotIn("--allowedTools", argv)

    def test_a_reply_with_no_cost_or_usage_reports_zeros_and_no_cost(self):
        _, out = self.call(stdout=json.dumps({"result": "ok"}))
        self.assertEqual({"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}, out["usage"])
        self.assertIsNone(out["cost_usd"])

    def test_a_non_json_reply_is_kept_as_text(self):
        _, out = self.call(stdout="plain words", code=2)
        self.assertEqual(("plain words", 0, 2), (out["text"], out["tokens"], out["code"]))

    def test_a_new_session_gets_an_id_we_chose_and_a_resumed_one_keeps_its_own(self):
        run, _ = self.call()
        argv = run.call_args_list[0][0][0]
        self.assertEqual(36, len(argv[argv.index("--session-id") + 1]))
        run, _ = self.call(resume="abc")
        self.assertNotIn("--session-id", run.call_args_list[0][0][0])

    def test_the_stop_reason_and_the_stderr_tail_come_back_on_a_failed_call(self):
        capped = json.dumps({"subtype": "error_max_turns", "terminal_reason": "max_turns", "is_error": True, "session_id": "abc", "errors": ["Reached maximum number of turns (30)"]})
        ran = mock.Mock(returncode=1, stdout=capped, stderr="x" * 2000 + "warn")
        with mock.patch("shutil.which", return_value="/bin/claude"), mock.patch.object(model.run_scope, "run", return_value=ran):
            out = model.run_cli("task", str(self.home))
        self.assertEqual((1, "max_turns", "abc"), (out["code"], out["stop"], out["session_id"]))
        self.assertIn("maximum number of turns", out["text"])
        self.assertEqual((model.STDERR_TAIL, True), (len(out["stderr"]), out["stderr"].endswith("warn")))

    def test_a_timeout_names_the_session_it_stopped(self):
        with mock.patch("shutil.which", return_value="/bin/claude"), mock.patch.object(model.run_scope, "run", side_effect=subprocess.TimeoutExpired("claude", 1)):
            with self.assertRaises(model.ModelTimeout) as caught:
                model.run_cli("task", str(self.home), resume="abc")
        self.assertEqual("abc", caught.exception.session_id)

    def test_a_project_settings_run_takes_the_project_sources_and_only_olivercodes_hooks(self):
        settings = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": 'python3 "/oc/scripts/hooks/pretool_guard.py"'},
            {"type": "command", "command": "my-own-notifier"}]}]}}
        path = self.home / "settings.json"
        path.write_text(json.dumps(settings))
        home = mock.patch.object(model, "claude_dir", return_value=path.parent)
        with home, mock.patch.dict(os.environ, {"OLIVERCODE_PROJECT_SETTINGS": "1"}):
            run, _ = self.call()
        argv = run.call_args_list[0][0][0]
        self.assertEqual("project,local", argv[argv.index("--setting-sources") + 1])
        hooks = json.loads(argv[argv.index("--settings") + 1])["hooks"]
        self.assertEqual({"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": 'python3 "/oc/scripts/hooks/pretool_guard.py"'}]}]}, hooks)

    def test_a_headless_run_turns_auto_memory_off_where_the_checkout_keeps_its_memory_unless_the_owner_set_it(self):
        # #1686: the owner's ~/.claude settings are left out of a project-only run, so the setting it passes is the one that counts.
        hook = {"type": "command", "command": 'python3 "/oc/scripts/hooks/wip_save.py"'}
        path = self.home / "settings.json"
        cases = [(True, {}, False), (True, {"autoMemoryEnabled": False}, False), (True, {"autoMemoryEnabled": True}, None), (False, {}, None)]
        for keeps, owner, expected in cases:
            path.write_text(json.dumps({**owner, "hooks": {"Stop": [{"hooks": [hook]}]}}))
            home = mock.patch.object(model, "claude_dir", return_value=path.parent)
            with home, \
                    mock.patch.object(model.claude_settings, "keeps_memory", return_value=keeps), \
                    mock.patch.dict(os.environ, {"OLIVERCODE_PROJECT_SETTINGS": "1"}):
                run, _ = self.call()
            passed = json.loads(run.call_args_list[0][0][0][run.call_args_list[0][0][0].index("--settings") + 1])
            self.assertEqual(expected, passed.get("autoMemoryEnabled"), (keeps, owner))
            self.assertIn("hooks", passed)

    def test_a_project_settings_run_refuses_to_start_when_no_olivercode_hook_is_installed(self):
        path = self.home / "settings.json"
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}))
        home = mock.patch.object(model, "claude_dir", return_value=path.parent)
        with home, \
                mock.patch("shutil.which", return_value="/bin/claude"), \
                mock.patch.object(model.run_scope, "run") as run, \
                mock.patch.dict(os.environ, {"OLIVERCODE_PROJECT_SETTINGS": "1"}):
            with self.assertRaisesRegex(model.ModelError, "install"):
                model.run_cli("task", str(self.home))
        run.assert_not_called()

    def test_the_project_setup_is_the_default_and_the_env_switch_set_to_0_opts_back_in_and_every_call_marks_itself_headless(self):
        path = self.home / "settings.json"
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": 'python3 "/oc/scripts/hooks/wip_save.py"'}]}]}}))
        home = mock.patch.object(model, "claude_dir", return_value=path.parent)
        with home, mock.patch.dict(os.environ):
            os.environ.pop("OLIVERCODE_PROJECT_SETTINGS", None)
            run, _ = self.call()
            self.assertIn("--setting-sources", run.call_args_list[0][0][0])
            first = run.call_args_list[0][1]["env"]["OLIVERCODE_HEADLESS"]
            with mock.patch.dict(os.environ, {"OLIVERCODE_PROJECT_SETTINGS": "0"}):
                run, _ = self.call()
            self.assertEqual(("1", "1"), (first, run.call_args_list[0][1]["env"]["OLIVERCODE_HEADLESS"]))
            self.assertNotIn("--setting-sources", run.call_args_list[0][0][0])

    def test_every_owner_sign_in_and_credential_path_stays_out_of_a_headless_call(self):
        signed_in = {k: "x" for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK")}
        with mock.patch.dict(os.environ, signed_in), mock.patch.object(model, "claude_dir", return_value=self.home):
            env = model.builder_env()
        self.assertEqual({}, {k: v for k, v in signed_in.items() if env.get(k)})
        denied = {rule for rule in model.FENCE["permissions"]["deny"]}
        for path in ("~/.ssh/**", "~/.aws/**", "~/.azure/**", "~/.gnupg/**", "~/.kube/**", "~/.config/gcloud/**", "~/.config/gh/**",
                     "~/.config/git/credentials", "~/.git-credentials", "~/.netrc", "~/.npmrc", "~/.pypirc", "~/.docker/config.json",
                     "~/Library/Keychains/**", "~/.claude/.credentials.json", "~/.claude/olivercode-builder-token"):
            self.assertIn(f"Read({path})", denied)
        self.assertIn("Bash(security:*)", denied)
        shell = {"AWS_SECRET_ACCESS_KEY": "x", "AWS_ACCESS_KEY_ID": "x", "DEPLOY_PRIVATE_KEY": "x", "npm_config__authToken": "x", "my.odd_TOKEN": "x", "PLAIN": "ok"}
        with mock.patch.dict(os.environ, shell), mock.patch.object(model, "builder_token", return_value="builder-tok"):
            run, _ = self.call()
        argv = run.call_args[0][0]
        entries = json.loads(argv[argv.index("--settings") + 1])["sandbox"]["credentials"]["envVars"]
        self.assertEqual({"deny"}, {entry["mode"] for entry in entries})
        envdeny = [entry["name"] for entry in entries]
        for name in ("AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "DEPLOY_PRIVATE_KEY", "npm_config__authToken", "AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_CUSTOM_HEADERS"):
            self.assertIn(name, envdeny)
        sent = run.call_args[1]["env"]
        self.assertEqual(("builder-tok", "ok"), (sent["GH_TOKEN"], sent["PLAIN"]))
        self.assertNotIn("GH_TOKEN", envdeny)
        self.assertNotIn("my.odd_TOKEN", sent)
        held = {"MY_TOKEN": "x", "my.odd_TOKEN": "x"}
        fence = model.build_fence(str(self.home), "/scratch", held)
        self.assertEqual({"MY_TOKEN": "x"}, held)  # a name a setting cannot hold leaves the environment
        self.assertIn("/scratch", fence["sandbox"]["filesystem"]["allowWrite"])
        self.assertIn({"name": "MY_TOKEN", "mode": "deny"}, fence["sandbox"]["credentials"]["envVars"])

    def test_a_missing_claude_command_says_how_to_get_it(self):
        with mock.patch("shutil.which", return_value=None):
            with self.assertRaisesRegex(model.ModelError, "sign in"):
                model.run_cli("task", str(self.home))


class TestSealed(unittest.TestCase):
    """A validation run sealed from the owner's sign-ins (#3684)."""

    def setUp(self):
        self.home = temp_dir(self, resolve=True)  # resolved: the profile denies the kernel's canonical path, so the planted test must plant under one too

    def repo(self):
        repo = scratch_repo(self.home / "repo")
        git(repo, "commit", "-q", "--allow-empty", "-m", "x")
        return repo

    def test_a_sealed_run_drops_sign_ins_and_its_macos_profile_denies_the_owners_setup(self):
        base = {"ANTHROPIC_API_KEY": "x", "ANTHROPIC_AUTH_TOKEN": "x", "GITHUB_TOKEN": "x", "GH_ENTERPRISE_TOKEN": "x",
                "GITHUB_ENTERPRISE_TOKEN": "x", "SSH_AUTH_SOCK": "x", "GH_TOKEN": "owner", "MY_API_KEY": "x", "A_SECRET": "x",
                "A_PASSWORD": "x", "SAFE_TOKENS": "kept", "PATH": "/bin"}
        repo = self.repo()
        git_dir = (repo / ".git").resolve()
        with mock.patch.object(model, "claude_dir", return_value=self.home / ".claude"), mock.patch.object(model.sys, "platform", "darwin"), \
                mock.patch.object(Path, "home", return_value=self.home):
            command, env = model.sealed(["true"], str(repo), base)
        self.assertEqual({}, {k: v for k, v in base.items() if k not in ("SAFE_TOKENS", "PATH", "GH_TOKEN") and env.get(k)})
        self.assertEqual("kept", env["SAFE_TOKENS"])
        self.assertEqual("no-builder-token", env["GH_TOKEN"])
        self.assertEqual(str(self.home / ".claude" / model.SEALED_GH_DIR), env["GH_CONFIG_DIR"])
        self.assertFalse((self.home / ".claude" / model.SEALED_GH_DIR).is_dir())
        self.assertEqual(("2", "credential.helper", "", "credential.helper", "!gh auth git-credential"),
                          (env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"], env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]))
        self.assertEqual("1", env[model.SEALED_ENV])
        self.assertEqual(("/usr/bin/sandbox-exec", "-p"), tuple(command[:2]))
        self.assertEqual(["true"], command[3:])
        profile = command[2]
        for path in model.CREDENTIALS:
            real = path.replace("~", str(self.home), 1)
            needle = f'(subpath "{real[:-3]}")' if path.endswith("/**") else f'(literal "{real}")'
            self.assertIn(needle, profile)
        for needle in (f'(literal "{self.home}/.claude/settings.json")', f'(subpath "{self.home}/Library/LaunchAgents")',
                       f'(literal "{self.home}/.zshrc")', f'(literal "{self.home}/.zshenv")', f'(literal "{self.home}/.gitconfig")',
                       f'(literal "{self.home}/.config/git/config")', f'(subpath "{model.Path(model.__file__).resolve().parents[2] / "scripts"}")', f'(subpath "{git_dir / "hooks"}")', f'(literal "{git_dir / "config"}")',
                       '(deny process-exec (literal "/usr/bin/security"))', '(allow process-exec (literal "/bin/ps") (with no-sandbox))'):
            self.assertIn(needle, profile)
        oc = Path(model.__file__).resolve().parents[2]  # when OliverCode is the repo under test, its own folders stay writable
        self.assertNotIn(f'(subpath "{oc / "scripts"}")', model._seal_profile(str(self.home), str(oc)))
        target = self.home / "elsewhere" / "launcher"  # each link is denied together with the file it points to
        target.parent.mkdir()
        target.write_text("x")
        (self.home / ".local" / "bin").mkdir(parents=True)
        (self.home / ".local" / "bin" / "olivercode").symlink_to(target)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": ""}):
            linked = model._seal_profile(str(self.home), str(repo))
        for needle in (f'(subpath "{self.home}/.local/bin/olivercode")', f'(subpath "{target.resolve()}")', f'(subpath "{self.home}/.olivercode/bin")'):
            self.assertIn(needle, linked)

    def test_a_sealed_run_adds_no_profile_when_already_sealed_headless_or_not_darwin(self):
        plain = ["bash", "scripts/validate.sh"]
        cases = (("darwin", model.SEALED_ENV), ("darwin", model.HEADLESS_ENV), ("linux", ""))
        for platform, marker in cases:
            with self.subTest(platform=platform, marker=marker), mock.patch.object(model.sys, "platform", platform):
                command, env = model.sealed(plain, str(self.home), {marker: "1", "SSH_AUTH_SOCK": "x"} if marker else {"SSH_AUTH_SOCK": "x"})
                self.assertEqual(plain, command)
                self.assertEqual("1", env[model.SEALED_ENV])
                self.assertNotIn("SSH_AUTH_SOCK", env)

    def test_planted_sign_ins_and_credential_files_do_not_reach_a_sealed_run(self):
        planted = []
        for path in model.CREDENTIALS:
            rel = path.removeprefix("~/")
            target = self.home / (f"{rel[:-3]}/secret" if rel.endswith("/**") else rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("PLANTED-SECRET")
            planted.append(target)
        repo = self.repo()
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", ""), "SSH_AUTH_SOCK": "planted-agent-value"}
        if os.environ.get(model.SEALED_ENV) == "1" or os.environ.get(model.HEADLESS_ENV) == "1":
            env[model.SEALED_ENV] = "1"  # this run is already sealed, so sandbox-exec cannot nest a second profile (#3684)
        probe = ["sh", "-c", 'echo "SSH_AUTH_SOCK=$SSH_AUTH_SOCK"; for f in "$@"; do cat "$f"; done', "_", *map(str, planted)]
        command, sealed_env = model.sealed(probe, str(repo), env)
        ran = subprocess.run(command, capture_output=True, text=True, timeout=30, env=sealed_env)
        whole = ran.stdout + ran.stderr
        self.assertNotIn("planted-agent-value", whole)
        if command[:1] == ["/usr/bin/sandbox-exec"]:  # a nested or non-macOS run adds no profile, so only the variable drop is provable there
            self.assertNotIn("PLANTED-SECRET", whole)
