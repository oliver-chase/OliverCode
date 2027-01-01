import json
import subprocess
import sys

from _support import REPO_ROOT, RepoCase, git, load_script

guard = load_script("scripts/hooks/commit_guard.py")


class TestCommitGuard(RepoCase):
    def test_refuses_a_commit_when_the_repo_has_gates_and_git_skips_them(self):
        self.gates(point_git_at_them=False)
        self.assertIn("core.hooksPath is unset", guard.reason('git commit -m "x"', self.repo))
        self.assertIn("core.hooksPath is unset", guard.reason(f'cd "{self.repo}" && git commit -m x', self.tmp))
        self.assertIn("core.hooksPath is unset", guard.reason(f'git -C "{self.repo}" commit -m x', self.tmp))
        for cmd in ('git commit -am "msg; with semicolon"', 'git commit -m "a && b"'):  # separators still reach the check
            self.assertIn("core.hooksPath is unset", guard.reason(cmd, self.repo), cmd)

    def test_an_alias_chain_is_followed_up_to_the_depth_limit_and_not_past_it(self):
        self.gates(point_git_at_them=True)
        chain = lambda n: "git " + " ".join(f"-c alias.a{k}=a{k + 1}" for k in range(n)) + f" -c alias.a{n}='commit -n' a0 -m x"
        self.assertIn("skips the repo's commit gates", guard.reason(chain(50), self.repo))
        # past the limit of 200 expansions, the chain is refused
        self.assertIn("alias chain is too deep to check", guard.reason(chain(250), self.repo))

    # Every way a session has tried to skip or redirect the gates, each refused in a repo whose gates run.
    SKIPS = (
        "git commit --no-verify -m x", "git commit -n -m x", "git commit --no-verify --message x", "git commit -nm x", "git commit -anm x",
        "git commit --no-verif -m x", "git commit --no-ver -m x", "git commit --no-v -m x",  # any prefix git accepts
        'git commit -m "a; b" --no-verify', "git commit -m 'x | y' -n",
        "git commit --no-verify -m \"$(cat <<'EOF'\nsubject; body | more && done\nEOF\n)\"",
        "git add .\ngit commit --no-verify -m x", "(git commit --no-verify -m x)", "env git commit --no-verify -m x",
        "true & git commit --no-verify -m x", "command git commit -n -m x", "FOO=1 git commit --no-verify -m x",
        "A=1 B=2 git commit -n -m x", "git add -A; git commit --no-verify -m x", "git add -A ;git commit -n -m x",
        "echo msg | git commit --no-verify -F -", "true || git commit -n -m x",
        'bash -c "git commit --no-verify -m x"', "sh -c 'git commit -n -m x'", 'eval "git commit --no-verify -m x"',
        "git --namespace ns commit -n -m x",
        "nice git commit --no-verify -m x", "nice -n 5 git commit -n -m x", "timeout 10 git commit --no-verify -m x",
        "sudo -u root git commit -n -m x", "env -i nice timeout 9 git commit --no-verify -m x",
        "git -c alias.ci='commit -n' ci -m x", 'git -c "alias.ci=commit --no-verify" ci -m x',
        "git -c alias.ci='commit -m y' ci -n", "git -c alias.CI='commit -n' ci -m x",
        "git -c Alias.CI='commit -n' ci -m x", "git -c alias.ci='!git commit -n' CI -m x",
        "git -c alias.ci='!f() { git commit -n -m x; }; f' ci", "git -c alias.a=ci -c alias.ci='commit -n' a -m x",
        "git -c alias.ci='!git ci2' -c alias.ci2='commit -n' ci -m x",
        "git " + " ".join(f"-c alias.a{k}='!git a{k + 1}'" for k in range(8)) + " -c alias.a8='commit -n' a0",
        "git -c alias.ci='!f() { git commit \"$@\"; }; f' ci -n -m x", "git -c alias.ci='!f() { git $1 -n -m x; }; f' ci commit",
        "git -c alias.ci='!f() { git commit ${1} -m x; }; f' ci -n",
        "git -c alias.ci='!f() { git commit \"${@}\"; }; f' ci -n -m x",
        "git -c alias.ci='!git -c alias.ci=\"commit -n\" ci' ci -m x", "V='commit -n' git --config-env=alias.ci=V ci -m x",
        "/usr/bin/git commit -n -m x", "echo `git commit -n -m x`",
        "git commit -n -F - <<EOF\nit's here\nEOF", "if true; then git commit -n; fi", "! git commit -n",
        "for f in a; do git commit -n; done", "bash <<EOF\ngit commit -n\nEOF", "function f { git commit -n; }; f",
        "if true; then bash <<EOF\ngit commit -n\nEOF\nfi", "{ git commit -n; }", "while :; do git commit -n; done",
        "bash -c 'cd /tmp'; git commit -n -m x",  # a `cd` inside the string ends with it
    )
    OVERRIDES = (
        "git -c core.hooksPath=/dev/null commit -m x", "git -ccore.hooksPath=/dev/null commit -m x",
        "git --config-env=core.hooksPath=X commit -m x",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x",
        "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null; git commit -m x",
        "GIT_CONFIG_PARAMETERS='core.hookspath=/dev/null' git commit -m x",
        "git config core.hooksPath /dev/null && git commit -m x", "git config --local core.hookspath /dev/null; git commit -m x",
        "git config --unset core.hooksPath && git commit -m x",
        "git -c alias.ci='-c core.hooksPath=/dev/null commit' ci -m x",
        "GIT_CONFIG_GLOBAL=/tmp/hooks.cfg git commit -m x", "GIT_CONFIG_GLOBAL=/tmp/hooks.cfg bash -c 'git commit -m x'",
    )
    ALLOWED = (
        'git add . && git commit -m "x"', 'git commit --message "- renamed x"', 'git commit -m "- renamed x"',
        "git commit --no-edit -m x", "git commit --no-verify=1 -m x",  # git rejects a value on --no-verify
        "git -c alias.ci=commit ci -m x", "git -c alias.a=b -c alias.b=a a",  # a loop git refuses
        "git config core.hooksPath .githooks && git commit -m x",  # the fix the refusal recommends
        "git config --local core.hooksPath ./.githooks; git commit -m x", "git config core.hooksPath && git commit -m x",
        "git commit -m -n", "git commit -mnote", "git commit -F notes.txt", 'echo "git commit -n" > notes.txt',
        "cat > f <<EOF\ngit commit -n\nEOF", "git commit -uno -m x", "git commit -Snewkey -m x", "git commit -auno -m x", 'bash -c "git commit -m x"',
        "bash -c 'export GIT_CONFIG_GLOBAL=/tmp/h.cfg'; git commit -m x",  # nor does its `export` outlive it
    )

    def test_every_skip_and_override_is_refused_and_ordinary_commits_pass(self):
        self.gates(point_git_at_them=True)
        for cmd in self.SKIPS:
            self.assertIn("skips the repo's commit gates", guard.reason(cmd, self.repo), repr(cmd))
        for cmd in self.OVERRIDES:
            self.assertIn("overrides core.hooksPath", guard.reason(cmd, self.repo), repr(cmd))
        for cmd in self.ALLOWED:
            self.assertEqual(guard.reason(cmd, self.repo), "", repr(cmd))
        for cmd in (f'git --git-dir "{self.repo}/.git" commit -n -m x', f'git --work-tree "{self.repo}" commit -n -m x',
                    f'git --git-dir="{self.repo}/.git" commit -n -m x', f'git --work-tree="{self.repo}" commit -n -m x',
                    f'GIT_DIR="{self.repo}/.git" git commit -n -m x', f'export GIT_DIR="{self.repo}/.git"; git commit -n -m x'):
            self.assertIn("--no-verify", guard.reason(cmd, self.tmp), cmd)  # the guard follows the command to the repo

    def test_git_pointed_at_another_hooks_folder_does_not_run_the_repos_gates(self):
        self.gates(point_git_at_them=False)
        other = self.repo / ".git" / "hooks"
        other.mkdir(parents=True, exist_ok=True)
        stub = other / "pre-commit"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        git(self.repo, "config", "core.hooksPath", ".git/hooks")
        self.assertIn(".githooks", guard.reason('git commit -m "x"', self.repo))

    def test_skipping_hooks_in_a_repo_with_no_gates_skips_nothing_and_is_allowed(self):
        self.assertEqual(guard.reason("git commit --no-verify -m x", self.repo), "")

    def test_the_hook_prints_a_deny_decision(self):
        self.gates(point_git_at_them=False)
        hook = REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py"
        # A verb split by quoting (git "com""mit" -n -m x) still reaches commit_guard.
        for command in ("git commit -m x", 'git "com""mit" -n -m x'):
            payload = json.dumps({"cwd": str(self.repo), "tool_input": {"command": command}})
            out = subprocess.run([sys.executable, str(hook)], input=payload,
                                 capture_output=True, text=True)
            decision = json.loads(out.stdout)["hookSpecificOutput"]
            self.assertEqual((out.returncode, decision["permissionDecision"]), (0, "deny"), command)
