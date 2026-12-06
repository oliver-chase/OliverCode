"""Tests for the Claude Code hooks in scripts/hooks/ and their settings merge.

These guard the fail-open one level above git: a repo that ships commit gates while git is
not pointed at them, and a commit that skips the gates on purpose. Each case runs against a
real temporary git repo.
"""

import json
import os
import re
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from _support import REPO_ROOT, git, load_script, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import claude_settings  # noqa: E402
from lib import cmd_install, local_config, maintain, placement  # noqa: E402

guard = load_script("scripts/hooks/commit_guard.py")
session = load_script("scripts/hooks/session_check.py")
watch_guard = load_script("scripts/hooks/watch_guard.py")


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self, "olivercode-claudehooks-", resolve=True)
        self.repo = scratch_repo(self.tmp / "repo")

    def gates(self, point_git_at_them: bool):
        hooks = self.repo / ".githooks"
        hooks.mkdir()
        pre = hooks / "pre-commit"
        pre.write_text("#!/bin/sh\nexit 0\n")
        pre.chmod(pre.stat().st_mode | stat.S_IXUSR)
        if point_git_at_them:
            git(self.repo, "config", "core.hooksPath", ".githooks")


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
        self.assertEqual("", guard.reason(chain(250), self.repo))  # past the limit of 200 expansions, the chain is not followed

    def test_allows_a_commit_when_the_gates_run(self):
        self.gates(point_git_at_them=True)
        self.assertEqual(guard.reason('git add . && git commit -m "x"', self.repo), "")

    # Every way a session has tried to skip or redirect the gates, each refused in a repo whose gates run.
    SKIPS = (
        "git commit --no-verify -m x", "git commit -n -m x", "git commit -nm x", "git commit -anm x",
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
        "git " + " ".join(f"-c alias.a{k}=a{k + 1}" for k in range(8)) + " -c alias.a8='commit -n' a0 -m x",
        "git " + " ".join(f"-c alias.a{k}='!git a{k + 1}'" for k in range(8)) + " -c alias.a8='commit -n' a0",
        "git -c alias.ci='!f() { git commit \"$@\"; }; f' ci -n -m x", "git -c alias.ci='!f() { git $1 -n -m x; }; f' ci commit",
        "git -c alias.ci='!f() { git commit ${1} -m x; }; f' ci -n",
        "git -c alias.ci='!f() { git commit \"${@}\"; }; f' ci -n -m x",
        "git -c alias.ci='!git -c alias.ci=\"commit -n\" ci' ci -m x", "V='commit -n' git --config-env=alias.ci=V ci -m x",
        "/usr/bin/git commit -n -m x", "echo `git commit -n -m x`",
        "git commit -n -F - <<EOF\nit's here\nEOF", "if true; then git commit -n; fi", "! git commit -n",
        "for f in a; do git commit -n; done", "bash <<EOF\ngit commit -n\nEOF",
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
        "GIT_CONFIG_GLOBAL=/tmp/hooks.cfg git commit -m x",
    )
    ALLOWED = (
        "git commit --no-edit -m x", "git commit --no-verify=1 -m x",  # git rejects a value on --no-verify
        "git -c alias.ci=commit ci -m x", "git -c alias.a=b -c alias.b=a a",  # a loop git refuses
        "git config core.hooksPath .githooks && git commit -m x",  # the fix the refusal recommends
        "git config --local core.hooksPath ./.githooks; git commit -m x", "git config core.hooksPath && git commit -m x",
        "git commit -m -n", "git commit -mnote", "git commit -F notes.txt", 'echo "git commit -n" > notes.txt',
        "cat > f <<EOF\ngit commit -n\nEOF", "git commit -uno -m x", "git commit -Snewkey -m x", "git commit -auno -m x", 'bash -c "git commit -m x"',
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
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        git(self.repo, "config", "core.hooksPath", ".git/hooks")
        self.assertIn(".githooks", guard.reason('git commit -m "x"', self.repo))

    def test_skipping_hooks_in_a_repo_with_no_gates_skips_nothing_and_is_allowed(self):
        self.assertEqual(guard.reason("git commit --no-verify -m x", self.repo), "")

    def test_the_hook_prints_a_deny_decision(self):
        self.gates(point_git_at_them=False)
        out = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py")],
                             input=json.dumps({"cwd": str(self.repo), "tool_input": {"command": "git commit -m x"}}),
                             capture_output=True, text=True)
        decision = json.loads(out.stdout)["hookSpecificOutput"]
        self.assertEqual((out.returncode, decision["permissionDecision"]), (0, "deny"))


class TestUpdateNotice(unittest.TestCase):
    """The session-start line that says the checkout trails its upstream branch (#1285)."""

    def setUp(self):
        self.tmp = temp_dir(self, "olivercode-update-", resolve=True)
        origin = scratch_repo(self.tmp / "origin.git", bare=True, branch="main")
        self.maker = scratch_repo(self.tmp / "maker", branch="main")
        self.commit(self.maker, "base")
        git(self.maker, "push", "-q", str(origin), "main")
        git(self.tmp, "clone", "-q", str(origin), "checkout")
        self.checkout = self.tmp / "checkout"
        self.origin = origin
        self.home = self.tmp / "home"
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OLIVERCODE_HEADLESS", None)

    def commit(self, repo, name):
        (repo / name).write_text(name)
        git(repo, "add", name)
        git(repo, "commit", "-q", "-m", name)

    def push_and_fetch(self, count):
        for n in range(count):
            self.commit(self.maker, f"c{n}")
        git(self.maker, "push", "-q", str(self.origin), "main")
        git(self.checkout, "fetch", "-q")

    def test_behind_prints_one_line_with_the_count(self):
        self.push_and_fetch(3)
        self.assertEqual(session.update_notes(self.checkout), ["3 OliverCode updates are available. Run `olivercode update`."])

    def test_level_prints_nothing(self):
        self.assertEqual(session.update_notes(self.checkout), [])

    def test_git_failure_or_no_upstream_prints_nothing(self):
        self.assertEqual(session.update_notes(self.tmp / "missing"), [])
        git(self.checkout, "branch", "--unset-upstream")
        self.assertEqual(session.update_notes(self.checkout), [])
        with mock.patch.object(session.subprocess, "run", side_effect=OSError("no git")):
            self.assertEqual(session.update_notes(self.checkout), [])

    def test_headless_session_prints_nothing_and_fetches_nothing(self):
        self.push_and_fetch(2)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}), mock.patch.object(session, "start_fetch") as popen:
            self.assertEqual(session.update_notes(self.checkout), [])
        popen.assert_not_called()

    def test_stale_fetch_starts_one_background_fetch_a_day(self):
        fetch_head = self.checkout / ".git" / "FETCH_HEAD"
        fetch_head.write_text("")
        with mock.patch.object(session, "start_fetch") as popen:  # a fresh fetch starts none
            session.update_notes(self.checkout)
        popen.assert_not_called()
        old = fetch_head.stat().st_mtime - 2 * 24 * 3600
        os.utime(fetch_head, (old, old))
        with mock.patch.object(session, "start_fetch") as popen:
            session.update_notes(self.checkout)
            session.update_notes(self.checkout)  # a second session within the day starts none
        popen.assert_called_once_with(self.checkout)
        self.assertTrue((self.home / "update-fetch-attempt").exists())

    def test_start_fetch_detaches_a_quiet_fetch(self):
        with mock.patch.object(session.subprocess, "Popen") as popen:
            session.start_fetch(self.checkout)
        self.assertEqual(popen.call_args.args[0][-2:], ["fetch", "--quiet"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


class TestInstallNotice(unittest.TestCase):
    """The session-start line that says the checkout's setup code changed and install has not run (#1824)."""

    LINE = "OliverCode changed and install has not run. Run `olivercode update`."

    def setUp(self):
        tmp = temp_dir(self, "olivercode-installnote-")
        self.root, self.claude = tmp / "oc", tmp / "claude"
        for name in (*cmd_install.SETUP_FILES, "scripts/other.py", "skills/one/SKILL.md"):
            self.write(name, "first\n")
        for name in cmd_install.SETUP_DEFINITIONS:
            self.write(name, (REPO_ROOT / name).read_text())
        self.claude.mkdir()
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": ""})
        env.start()
        self.addCleanup(env.stop)

    def write(self, name, text):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text)

    def notes(self):
        return session.install_notes(self.claude, self.root)

    def test_only_a_change_to_what_install_sets_up_prints_the_line_until_install_runs_again(self):
        self.assertEqual([], self.notes())  # never installed
        cmd_install._write_record(self.claude, {})  # an older release's record holds no stamp
        self.assertEqual([self.LINE], self.notes())
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual([], self.notes())
        self.assertEqual(self.LINE, session.payload([self.LINE], [session.Note(self.LINE, True)])["systemMessage"])
        update = "3 OliverCode updates are available. Run `olivercode update`."
        out = session.payload(["OliverCode session check: " + update], [session.Note(update, True)])
        self.assertEqual(update, out["systemMessage"])
        self.assertIn(update, out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("systemMessage", session.payload(["OliverCode session check: other"], ["other"]))
        inside = "Run `git checkout main`, then run `olivercode update`"  # a note that holds the command in its own text is not the update line
        self.assertNotIn("systemMessage", session.payload([inside], [inside]))
        for name in (*cmd_install.SETUP_FILES, "skills/two/SKILL.md"):
            with self.subTest(name):
                cmd_install._write_record(self.claude, {}, cmd_install.setup_stamp(self.root))
                self.assertEqual([], self.notes())
                self.write(name, "changed\n")
                self.assertEqual([self.LINE], self.notes())
        for name, old, new in (("health_checks.py", "AUTO_COMPACT_WINDOW = 283_000", "AUTO_COMPACT_WINDOW = 300_000"),
                               ("maintain.py", '"Hour": 6,', '"Hour": 7,'),
                               ("maintain.py", 'shutil.which("python3") or', 'shutil.which("python") or'),
                               ("cmd_ghreplay.py", '"StartInterval": 600', '"StartInterval": 900'),
                               ("cmd_ghreplay.py", '"com.olivercode.gh-replay"', '"com.olivercode.replay"')):
            with self.subTest(new):
                cmd_install._write_record(self.claude, {}, cmd_install.setup_stamp(self.root))
                text = (self.root / "scripts/lib" / name).read_text()
                self.assertIn(old, text)
                self.write(f"scripts/lib/{name}", text.replace(old, new))
                self.assertEqual([self.LINE], self.notes())
        cmd_install._write_record(self.claude, {}, cmd_install.setup_stamp(self.root))
        self.write("scripts/other.py", "changed\n")
        self.write("skills/one/SKILL.md", "changed\n")
        for name in cmd_install.SETUP_DEFINITIONS:
            self.write(name, (self.root / name).read_text() + "\nunrelated = 1\n")
        self.assertEqual([], self.notes())


class TestSessionCheck(RepoCase):
    def setUp(self):
        super().setUp()
        self.claude = self.tmp / "claude"
        self.claude.mkdir()

    def lagging_checkout(self):
        """self.repo is main, one commit behind origin/main, as a landing leaves a checkout (#823)."""
        git(self.repo, "branch", "-M", "main")
        git(self.repo, "remote", "add", "origin", str(scratch_repo(self.tmp / "origin.git", bare=True, branch="main")))
        for name in ("a", "b"):
            (self.repo / f"{name}.txt").write_text(name)
            git(self.repo, "add", "."); git(self.repo, "commit", "-qm", name)
            git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "reset", "-q", "--hard", "HEAD~1")

    def test_a_clean_lagging_checkout_is_left_alone_at_session_start(self):
        self.lagging_checkout()
        before = git(self.repo, "rev-parse", "HEAD").stdout
        with mock.patch.object(local_config, "OC_ROOT", self.repo), mock.patch.object(maintain, "fast_forward") as ff:
            session.checkout_notes()
        ff.assert_not_called()
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout)

    def test_an_edited_checkout_stays_as_it_is_and_is_named_at_session_start(self):
        self.lagging_checkout()
        (self.repo / "a.txt").write_text("edit")
        with mock.patch.object(local_config, "OC_ROOT", self.repo):
            notes = session.checkout_notes()
        self.assertIn("trails origin/main by 1", notes[0])  # a merged fix that cannot reach the checkout is named (#823)
        self.assertEqual("edit", (self.repo / "a.txt").read_text())

    def test_names_gates_that_git_skips(self):
        self.gates(point_git_at_them=False)
        text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("Commits are refused", text)
        self.assertIn("the gates are not running", text)
        self.assertIn("olivercode sync-hooks", text)
        self.assertIn("core.hooksPath is unset", text)
        self.assertIn("config core.hooksPath .githooks", text)
        git(self.repo, "config", "core.hooksPath", ".git/hooks")  # set, but not to the repo's gates
        text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("never run", text)
        self.assertIn("config core.hooksPath .githooks", text)

    def test_names_old_uncommitted_work_in_a_main_checkout(self):
        old = self.repo / "old.txt"
        old.write_text("x")
        os.utime(old, (time.time() - 12 * 86400,) * 2)
        (self.repo / "fresh.txt").write_text("x")
        text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("2 uncommitted file(s), the oldest edit 12 days old", text)
        self.assertIn(f"git -C {self.repo} checkout -- . && git -C {self.repo} clean -fd", text)
        self.assertNotIn("reset --hard", text)
        self.assertIn("(#<story>)", text)
        self.assertNotIn("-m WIP", text)
        self.assertIn("clean -fd", text)
        old.unlink()  # every changed file is now fresh
        self.assertNotIn("uncommitted", " ".join(session.notes(self.repo, self.claude)))

    def test_names_a_repo_with_no_gates(self):
        self.assertIn("no commit gates", " ".join(session.notes(self.repo, self.claude)))

    def test_a_headless_start_runs_no_placement_scan(self):
        self.addCleanup(setattr, session, "checkout_notes", session.checkout_notes)
        session.checkout_notes = lambda: []  # the checkout under test trails origin/main whenever main moves
        with mock.patch.object(placement, "findings", return_value=[]) as scan, mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            session.notes(self.tmp, self.claude)
        scan.assert_not_called()
        with mock.patch.object(placement, "findings", return_value=[]) as scan, mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": ""}):
            session.notes(self.tmp, self.claude)
        scan.assert_called_once()

    def test_says_nothing_when_all_is_well(self):
        self.gates(point_git_at_them=True)
        self.addCleanup(setattr, session, "placement_notes", session.placement_notes)
        session.placement_notes = lambda: []  # this machine's own repos are not the subject here
        self.addCleanup(setattr, session, "checkout_notes", session.checkout_notes)
        session.checkout_notes = lambda: []  # the checkout under test is this worktree, which trails origin/main whenever main moves
        self.assertEqual(session.notes(self.repo, self.claude), [])
        self.assertEqual(session.notes(self.tmp, self.claude), [])  # not a git repo

    def test_names_a_broken_rules_link(self):
        os.symlink(self.tmp / "gone.md", self.claude / "CLAUDE.md")
        self.assertIn("broken link", " ".join(session.notes(self.tmp, self.claude)))


class TestWatchGuard(unittest.TestCase):
    """#1490: a watch that wakes a session on every drain event is refused, and a one-off read or a foreground watch passes.
    #1614: a wait loop on pgrep with no time limit or attempt count is refused with the bounded form."""

    LOG = "~/.olivercode/run-log.jsonl"
    LOOP = "until ! pgrep -f scripts/validate.sh >/dev/null; do sleep 10; done"

    def decision(self, tool, command, background=False):
        payload = {"tool_name": tool, "tool_input": {"command": command, **({"run_in_background": True} if background else {})}, "cwd": "/"}
        return watch_guard.reason(payload)

    def test_a_per_event_watcher_is_refused_in_monitor_and_in_the_background(self):
        for command in (f"tail -f {self.LOG}", f"tail -F {self.LOG} | grep --line-buffered landed", f"tail -n0 -qF {self.LOG}",
                        f"tail --follow=name {self.LOG}", f"f={self.LOG}; nohup tail -f \"$f\"", f"while true; do grep landed {self.LOG}; sleep 30; done",
                        f"until grep -q run-end {self.LOG}; do sleep 5; done", f"bash -c 'tail -f {self.LOG}'", "olivercode watch oc-staging",
                        "cd /tmp && python3 /oc/scripts/olivercode watch", "while true; do olivercode watch r; done"):
            for tool, background in (("Monitor", False), ("Bash", True)):
                self.assertIn("olivercode watch REPO --until-exit", self.decision(tool, command, background), command)

    def test_one_off_reads_a_foreground_watch_and_the_quiet_watch_pass(self):
        for command in (f"cat {self.LOG}", f"grep landed {self.LOG}", f"jq . {self.LOG}", f"tail -n 5 {self.LOG}", "tail -f server.log",
                        "olivercode watch oc-staging --until-exit", "for f in a b; do echo $f; done", "git log --grep 'olivercode watch'"):
            self.assertEqual("", self.decision("Bash", command, True), command)
        for command in (f"tail -f {self.LOG}", "olivercode watch oc-staging"):
            self.assertEqual("", self.decision("Bash", command), command)

    def test_an_unbounded_process_wait_is_refused_with_the_bounded_form(self):
        LOOP = self.LOOP
        for command in (LOOP, "while pgrep -f x; do sleep 5; done", "while true; do pgrep x || break; sleep 5; done",
                        "while :\ndo\n  if ! pgrep -qf x; then break; fi\n  sleep 5\ndone\necho done", f"cd /tmp && {LOOP}; echo finished",
                        f"bash -c '{LOOP}'", f"nohup sh -lc '{LOOP}' > /dev/null 2>&1 &", f"eval '{LOOP}'", f"bash <<'EOF'\n{LOOP}\nEOF",
                        "while [ $(pgrep -f x | wc -l) -gt 0 ]; do sleep 5; done", "while (( $(pgrep -c x) > 0 )); do sleep 5; done",
                        "n=0; while pgrep x; do sleep 5; n=$((n+1)); echo $n; done", f"timeout 5 true; {LOOP}",
                        "while timeout 5 pgrep x; do sleep 5; done", "while pgrep x | head -1; do sleep 5; done",
                        f"for f in a b; do {LOOP}; done", f"bash <<'EOF'\n{LOOP}\nEOF\ntimeout 5 true",
                        'while [ -n "$(pgrep -f x)" ]; do sleep 5; done', 'while [[ "$(sudo pgrep x | wc -l)" -ne 0 ]]; do sleep 5; done',
                        'while test -n "`pgrep x`"; do sleep 5; done', "while pgrep x > /dev/null; do sleep 5; n=$((n+1)); done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 10; t=$((t+0)); done",
                        "while pgrep -f my-app && [ 1 -eq 1 ]; do sleep 5; done"):
            for tool, background in (("Bash", True), ("Bash", False), ("Monitor", False)):
                self.assertIn("for i in $(seq 60)", self.decision(tool, command, background), command)

    def test_a_loop_with_an_attempt_count_or_a_timeout_runs(self):
        LOOP = self.LOOP
        for command in (f"timeout 600 bash -c '{LOOP}'", f"gtimeout -k 5 10m sh -c '{LOOP}'", f"nohup timeout 600 zsh -c '{LOOP}' &",
                        "for i in $(seq 60); do pgrep -f x >/dev/null || break; sleep 10; done",
                        "n=0; until ! pgrep -f x || [ $n -ge 60 ]; do sleep 10; n=$((n+1)); done",
                        "n=0; while pgrep x && [ $n -lt 60 ]; do sleep 10; ((n++)); done",
                        "i=0; while pgrep x; do sleep 5; i=$((i + 1)); [ $i -ge 60 ] && break; done",
                        "n=0; while pgrep x && (( n++ < 60 )); do sleep 5; done", "n=60; while pgrep x && ((n-- > 0)) && [ $n -gt 0 ]; do sleep 5; done",
                        "while pgrep x && [ $SECONDS -lt 600 ]; do sleep 5; done",
                        "end=$(($(date +%s)+600)); while pgrep x && [ $(date +%s) -lt $end ]; do sleep 5; done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 10; t=$((t+10)); done",
                        't=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t="$(($t+$step))"; done',
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t=$((2+t)); done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t=$(expr $t + 2); done",
                        "n=60; while pgrep x && [ $n -gt 0 ]; do sleep 5; n=$((n-2)); done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); [ $i -eq 60 ] && break; done",
                        "i=0; while pgrep x && [ $i -ne 60 ]; do sleep 5; ((i++)); done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); (( i > 60 )) && break; done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); ((i>=max)) && break; done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); [[ $i > 5 ]] && break; done",
                        "i=0; while ((i++<60)) && pgrep x; do sleep 5; done", "i=60; while ((i-->0)) && pgrep x; do sleep 5; done",
                        f"timeout 600 bash <<'EOF'\n{LOOP}\nEOF", f"cd /tmp\nnohup gtimeout 600 sh <<EOF\n{LOOP}\nEOF"):
            self.assertEqual("", self.decision("Bash", command, True), command)

    def test_other_loops_and_quoted_text_run(self):
        LOOP = self.LOOP
        for command in ("pgrep -f x", "sleep 5; pgrep x", "until curl -s localhost; do sleep 5; done", "pgrep x; until test -f y; do sleep 1; done",
                        "while read p; do pgrep \"$p\"; done < names", f"git commit -m '{LOOP}'", f"echo \"{LOOP}\"",
                        f"cat > wait.sh <<'EOF'\n{LOOP}\nEOF"):
            self.assertEqual("", self.decision("Bash", command, True), command)

    def test_the_bounded_forms_the_message_shows_run(self):
        forms = [form for form in re.findall(r"`([^`]+)`", watch_guard.ENDLESS) if " " in form]
        self.assertTrue(forms)
        for form in forms:
            self.assertEqual("", self.decision("Bash", form, True), form)

    def test_the_pretool_hook_denies_a_monitor_and_install_matches_it(self):
        payload = {"tool_name": "Monitor", "tool_input": {"command": f"tail -f {self.LOG}"}, "cwd": "/"}
        out = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py")], input=json.dumps(payload),
                             capture_output=True, text=True, env={**os.environ, "OLIVERCODE_HOME": str(temp_dir(self, "olivercode-watch-"))})
        self.assertEqual("deny", json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"])
        old = {"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": claude_settings._command("pretool_guard.py", claude_settings.HOOKS_DIR)}]}
        groups = claude_settings.merge({"hooks": {"PreToolUse": [old]}})["hooks"]["PreToolUse"]
        self.assertEqual(1, len(groups))
        self.assertIn("Monitor", groups[0]["matcher"].split("|"))
