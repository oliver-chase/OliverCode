"""The pre-push hook blocks a history rewrite, and a secret or a personal address in any commit the push sends."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, git_env, scratch_repo, temp_dir
from test_precommit_gates import MINE, THEIRS

HOOK = REPO_ROOT / "core" / "templates" / "project" / "pre-push"
# Built at runtime so this file never holds a value the secret gates would match.
TOKEN = "ghp_" + "a" * 36
Z, ONES = "0" * 40, "1" * 40
MAIN = "refs/heads/main {sha} refs/heads/main "
# (commits as (file, content), with None for an empty commit whose subject is the name; the ref line git hands the
# hook; env, where None unsets; exit code, or None when only the words matter; words, where "!" must be absent).
HOOK_ROWS = [
    ([("WIP #642: partial commit-msg closes check, not validated", None)], MAIN + "{base}", {}, 1, ["WIP #642", "{short}"]),
    ([("Wipe the cache (#12)", None), ("Add the check (#13)", None)], MAIN + "{base}", {}, 0, []),
    *[([("w.txt", "w\n")], "refs/heads/main {sha} " + ref + " " + Z, {"ALLOW_BRANCH_PUSH": None}, 1,
       ["land it on main", "discard it", "olivercode wip", "ALLOW_BRANCH_PUSH=1"]) for ref in ("refs/heads/wip-x", "refs/heads/story-1")],
    ([("m.txt", "m\n")], MAIN + ONES, {"ALLOW_BRANCH_PUSH": None}, None, ["!not the default branch"]),
    ([("m.txt", "m\n")], f"(delete) {Z} refs/heads/wip-x {{sha}}", {"ALLOW_BRANCH_PUSH": None}, 0, []),
    # A remote commit this clone lacks is a rewrite that ALLOW_FORCE_PUSH=1 lets through, and gate 2 still scans it.
    ([("s.txt", f"tok={TOKEN}\n")], MAIN + ONES, {"ALLOW_FORCE_PUSH": "1"}, 1, ["potential secret leak", "s.txt:1"]),
    ([("ok.txt", "fine\n")], MAIN + ONES, {}, 1, ["force-pushed", "ALLOW_FORCE_PUSH"]),
    # A secret in a commit message blocks and names the pattern, and a byte that is not UTF-8 ahead of a secret in a patch does not hide it.
    ([(f"tok {TOKEN} (#1)", None)], MAIN + "{base}", {}, 1, ["commit message that matches secret pattern", "gh[pousr]_", "!" + TOKEN]),
    ([("latin.bin", b"caf\xe9 tok=" + TOKEN.encode() + b"\n")], MAIN + "{base}", {}, 1, ["latin.bin:1"]),
]


class PrePush(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """One remote and one clone, built once and copied for each test."""
        cls._template = Path(tempfile.mkdtemp(prefix="pre-push-template-"))
        cls.env = git_env(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                          GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com", ALLOW_BRANCH_PUSH="1")
        remote = scratch_repo(cls._template / "remote.git", bare=True)
        work = scratch_repo(cls._template / "work", branch="main", identity=False)
        (work / "a.txt").write_text("a\n")
        for args in (("add", "a.txt"), ("commit", "-q", "-m", "a.txt"),
                     ("remote", "add", "origin", str(remote)), ("push", "-q", "origin", "main")):
            subprocess.run(["git", *args], cwd=work, env=cls.env, check=True, capture_output=True)
        # Gate 5 needs a launcher; this one reports a passing validation, since these tests cover Gates 0 to 5.
        launcher = cls._template / "olivercode"
        launcher.write_text("#!/bin/sh\nexit 0\n")
        launcher.chmod(0o755)
        cls.env["OLIVERCODE_LAUNCHER"] = str(launcher)
        hook = work / ".git" / "hooks" / "pre-push"
        shutil.copy(HOOK, hook)
        hook.chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._template, ignore_errors=True)

    def setUp(self):
        self.tmp = temp_dir(self, "pre-push-")
        shutil.copytree(self._template / "remote.git", self.tmp / "remote.git", symlinks=True)
        shutil.copytree(self._template / "work", self.tmp / "work", symlinks=True)
        self.remote = self.tmp / "remote.git"
        self.work = self.tmp / "work"
        self.git("remote", "set-url", "origin", str(self.remote))

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, env=self.env,
                              capture_output=True, text=True)

    def commit(self, name, content):
        (self.work / name).write_bytes(content) if isinstance(content, bytes) else (self.work / name).write_text(content)
        self.git("add", name)
        self.git("commit", "-q", "-m", name)

    def push(self, *args):
        result = self.git("push", "origin", *args)
        # The hook prints to stdout and git prints to stderr; the tests read both.
        result.output = result.stdout + result.stderr
        return result

    def run_hook(self, lines, **env):
        hook = self.work / ".git" / "hooks" / "pre-push"
        env = {k: v for k, v in {**self.env, **env}.items() if v is not None}
        done = subprocess.run([str(hook), "origin", str(self.remote)], cwd=self.work, env=env, input=lines, capture_output=True, text=True)
        return done.returncode, done.stdout + done.stderr

    def test_each_ref_line_gets_its_verdict(self):
        for commits, line, env, code, words in HOOK_ROWS:
            with self.subTest(line=line, commits=commits):
                self.setUp()
                for name, content in commits:
                    if content is None:
                        self.git("commit", "-q", "--allow-empty", "-m", name)
                    else:
                        self.commit(name, content)
                sha = self.git("rev-parse", "HEAD").stdout.strip()
                base = self.git("rev-parse", f"HEAD~{len(commits)}").stdout.strip()
                got, out = self.run_hook(line.format(sha=sha, base=base) + "\n", **env)
                if code is not None:
                    self.assertEqual(code, 0 if got == 0 else 1, out)
                for word in words:
                    word = word.replace("{short}", sha[:7])
                    (self.assertNotIn if word.startswith("!") else self.assertIn)(word.lstrip("!"), out)

    def test_the_launcher_is_never_taken_from_the_repo_being_pushed(self):
        home = self.tmp / "home"
        # With no install record and no launcher setting, the repo's own scripts/validate.sh speaks for the push.
        base = self.git("rev-parse", "HEAD").stdout.strip()
        for code, validate, dirty, pushed, words in ((0, "exit 0", False, None, ["checking", "Gate 5 passed"]),
                                                      (1, "echo FAILED-CHECK; exit 1", False, None, ["FAILED-CHECK", "scripts/validate.sh failed"]),
                                                      (1, "exit 0", True, None, ["clean checkout", "commit or stash"]),
                                                      (1, "exit 0", False, base, ["clean checkout", "check out the commit"]),
                                                      (1, None, False, None, ["no scripts/validate.sh"])):
            with self.subTest(validate=validate, dirty=dirty, pushed=pushed):
                self.setUp()
                planted = self.work / "scripts" / "olivercode"
                planted.parent.mkdir(exist_ok=True)
                planted.write_text("#!/bin/sh\ntouch ran\nexit 0\n")
                planted.chmod(0o755)
                if validate:
                    (self.work / "scripts" / "validate.sh").write_text(f"echo checking\n{validate}\n")
                self.git("add", "scripts")
                self.git("commit", "-q", "-m", "scripts")
                if dirty:
                    (self.work / "a.txt").write_text("changed\n")
                sha = pushed or self.git("rev-parse", "HEAD").stdout.strip()
                home.mkdir(exist_ok=True)
                got, out = self.run_hook(MAIN.format(sha=sha) + sha + "\n", OLIVERCODE_LAUNCHER=None,
                                         HOME=str(home), OLIVERCODE_HOME=str(home), PATH="/usr/bin:/bin")
                self.assertEqual(code, got, out)
                for word in words:
                    self.assertIn(word, out)
                self.assertFalse((self.work / "ran").exists())
        self.setUp()
        planted = self.work / "scripts" / "olivercode"
        planted.parent.mkdir(exist_ok=True)
        planted.write_text("#!/bin/sh\ntouch ran\nexit 0\n")
        planted.chmod(0o755)
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        (home / ".claude" / ".olivercode-install.json").write_text("{}")
        sha = self.git("rev-parse", "HEAD").stdout.strip()
        got, out = self.run_hook(MAIN.format(sha=sha) + sha + "\n", OLIVERCODE_LAUNCHER=None,
                                 HOME=str(home), OLIVERCODE_HOME=str(home), PATH="/usr/bin:/bin")
        self.assertEqual(1, got, out)
        self.assertIn("PUSH BLOCKED: the launcher is missing.", out)
        self.assertFalse((self.work / "ran").exists())
        # A launcher setting that points nowhere is refused the same way.
        got, out = self.run_hook(MAIN.format(sha=sha) + sha + "\n", HOME=str(home), OLIVERCODE_HOME=str(home), PATH="/usr/bin:/bin",
                                 OLIVERCODE_LAUNCHER=str(self.tmp / "none"))
        self.assertEqual(1, got, out)
        self.assertIn("export OLIVERCODE_LAUNCHER", out)
        # A linked CLAUDE.md still names the launcher, and the hook runs that one.
        install = self.tmp / "install"
        (install / "scripts").mkdir(parents=True)
        linked = install / "scripts" / "olivercode"
        linked.write_text(f"#!/bin/sh\ntouch {install}/used\nexit 0\n")
        linked.chmod(0o755)
        (home / ".claude").mkdir(exist_ok=True)
        (home / ".claude" / "CLAUDE.md").symlink_to(install / "CLAUDE.md")
        got, out = self.run_hook(MAIN.format(sha=sha) + sha + "\n", OLIVERCODE_LAUNCHER=None,
                                 HOME=str(home), OLIVERCODE_HOME=str(home), PATH="/usr/bin:/bin")
        self.assertEqual(0, got, out)
        self.assertTrue((install / "used").exists())
        self.assertFalse((self.work / "ran").exists())

    def test_a_real_push_of_a_refspec_to_a_work_branch_is_refused(self):
        self.commit("w.txt", "w\n")
        self.env.pop("ALLOW_BRANCH_PUSH")
        try:
            result = self.push("HEAD:refs/heads/wip-x")
        finally:
            self.env["ALLOW_BRANCH_PUSH"] = "1"
        self.assertNotEqual(result.returncode, 0, result.output)
        self.assertEqual("", self.git("branch", "--list", "wip-x", cwd=self.remote).stdout.strip())

    def test_the_override_pushes_a_branch_and_says_so(self):
        self.commit("w.txt", "w\n")
        result = self.push("HEAD:refs/heads/wip-x")
        self.assertEqual(result.returncode, 0, result.output)
        self.assertIn("ALLOW_BRANCH_PUSH=1 used", result.output)

    def test_a_secret_on_a_new_branch_blocks(self):
        for name, setting in (("plain", None), ("color", ("config", "color.ui", "always")), ("-diff", ("attr", "*.txt -diff"))):
            with self.subTest(name):
                self.setUp()
                if setting and setting[0] == "config":
                    self.git(*setting)
                elif setting:
                    (self.work / ".gitattributes").write_text(setting[1] + "\n")
                self.git("checkout", "-q", "-b", "feat")
                self.commit("s.txt", f"x\ntok={TOKEN}\n")
                result = self.push("feat")
                self.assertNotEqual(result.returncode, 0, result.output)
                self.assertIn("potential secret leak", result.output)
                self.assertIn("s.txt:2", result.output)
                self.assertNotIn(TOKEN, result.output)

    def test_a_failed_log_read_blocks(self):
        code, out = self.run_hook(f"refs/heads/main {ONES} refs/heads/main {Z}\n")
        self.assertEqual(code, 1, out)
        self.assertIn("git log could not read", out)

    def test_a_secret_added_then_removed_inside_the_range_blocks(self):
        self.commit("s.txt", f"tok={TOKEN}\n")
        self.commit("s.txt", "tok=gone\n")
        result = self.push("main")
        self.assertNotEqual(result.returncode, 0, result.output)
        self.assertIn("potential secret leak", result.output)

    def test_a_secret_added_in_a_merge_resolution_blocks(self):
        self.git("checkout", "-q", "-b", "f1")
        self.commit("f1.txt", "f1\n")
        self.git("checkout", "-q", "main")
        self.commit("f2.txt", "f2\n")
        self.git("merge", "-q", "--no-commit", "f1")
        (self.work / "evil.txt").write_text(f"tok={TOKEN}\n")
        self.git("add", "evil.txt")
        self.git("commit", "-q", "-m", "merge")
        self.assertNotEqual(self.push("main").returncode, 0)

    def test_a_new_branch_is_scanned_against_the_remote_it_goes_to(self):
        self.git("checkout", "-q", "-b", "feat")
        self.commit("s.txt", f"tok={TOKEN}\n")
        self.git("update-ref", "refs/remotes/other/feat", "HEAD")
        self.assertNotEqual(self.push("feat").returncode, 0)

    def test_a_history_rewrite_blocks(self):
        self.commit("b.txt", "b\n")
        self.push("main")
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.commit("c.txt", "c\n")
        result = self.push("--force", "main")
        self.assertNotEqual(result.returncode, 0, result.output)
        self.assertIn("history rewrite", result.output)

    def public_repo(self, variant="pre-commit"):
        """My git settings, and the variant's pre-commit beside the push hook, not executable so only the push is checked."""
        beside = self.work / ".git" / "hooks" / "pre-commit"
        shutil.copy(HOOK.with_name(variant), beside)
        beside.chmod(0o644)
        self.git("config", "user.name", "Pat Example")
        self.git("config", "user.email", "1+pat" + "@" + "users.noreply.github.com")

    def made_by(self, role, name, address, *args):
        """Run a git command that records NAME and ADDRESS as ROLE, and return the new commit's short hash."""
        env = {**self.env, f"GIT_{role}_NAME": name, f"GIT_{role}_EMAIL": address}
        subprocess.run(["git", *args], cwd=self.work, env=env, check=True, capture_output=True)
        return self.git("rev-parse", "--short", "HEAD").stdout.strip()

    def side_branch(self):
        self.git("checkout", "-q", "-b", "side")
        self.commit("side.txt", "side\n")
        self.git("checkout", "-q", "main")
        self.commit("main.txt", "main\n")

    def assertRefused(self, result, short, role):
        self.assertNotEqual(result.returncode, 0, result.output)
        for words in (f"commit {short} carries your personal {role} address", "git config user.email", "noreply",
                      "unpushed commits", "publicAddresses"):
            self.assertIn(words, result.output)
        self.assertNotIn(MINE, result.output.lower())

    def test_a_commit_that_ran_no_commit_check_is_refused_when_it_carries_my_address(self):
        for command in (("merge", "-q", "--no-ff", "-m", "merge", "side"), ("cherry-pick", "side"),
                        ("rebase", "-q", "side")):
            for role, name, address in (("COMMITTER", "t", MINE), ("AUTHOR", "pat example", MINE)):
                if role == "AUTHOR" and command[0] != "merge":
                    continue   # a cherry-pick and a rebase keep the author
                with self.subTest(command[0], role=role):
                    self.setUp()
                    self.public_repo()
                    if role == "COMMITTER":   # mine by address here, by the name beside it for the author
                        self.git("config", "user.email", MINE)
                    self.side_branch()
                    short = self.made_by(role, name, address, *command)
                    self.assertRefused(self.push("main"), short, role.lower())

    def test_another_persons_commit_is_merged_and_pushed(self):
        self.public_repo()
        self.git("checkout", "-q", "-b", "side")
        self.made_by("AUTHOR", "Ada", THEIRS, "commit", "-q", "--allow-empty", "-m", "theirs")
        self.made_by("COMMITTER", "Ada", THEIRS, "commit", "-q", "--allow-empty", "-m", "also theirs")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "side")
        result = self.push("main")
        self.assertEqual(result.returncode, 0, result.output)
        self.assertIn("Gate 4 passed", result.output)

    def test_published_commits_refuse_nothing(self):
        self.public_repo()
        self.made_by("COMMITTER", "Pat Example", MINE, "commit", "-q", "--allow-empty", "-m", "old")
        held = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.push("--no-verify", "main").returncode, 0)
        self.commit("new.txt", "new\n")
        for refspec in ("main", "HEAD:refs/heads/feat"):
            result = self.push(refspec)
            self.assertEqual(result.returncode, 0, result.output)
        # A commit the remote holds counts as published with no tracking ref left.
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.git("update-ref", "-d", "refs/remotes/origin/feat")
        sha = self.git("rev-parse", "HEAD").stdout.strip()
        code, out = self.run_hook(MAIN.format(sha=sha) + held + "\n")
        self.assertEqual(code, 0, out)
        code, out = self.run_hook(MAIN.format(sha=sha) + Z + "\n")
        self.assertNotEqual(code, 0, out)

    def test_a_published_address_in_head_is_pushed(self):
        for entry in (MINE.upper(), "@mail.example"):
            with self.subTest(entry):
                self.setUp()
                self.public_repo()
                (self.work / "docs").mkdir()
                self.commit("docs/PII-GATE.json", json.dumps({"publicAddresses": [entry]}) + "\n")
                self.made_by("COMMITTER", "Pat Example", MINE, "commit", "-q", "--allow-empty", "-m", "work")
                result = self.push("main")
                self.assertEqual(result.returncode, 0, result.output)
        with self.subTest("the list at the pushed sha, not HEAD"):
            self.setUp()
            self.public_repo()
            (self.work / "docs").mkdir()
            self.commit("docs/PII-GATE.json", json.dumps({"publicAddresses": [MINE]}) + "\n")
            self.made_by("COMMITTER", "Pat Example", MINE, "commit", "-q", "--allow-empty", "-m", "work")
            self.commit("docs/PII-GATE.json", json.dumps({"publicAddresses": []}) + "\n")  # HEAD drops the entry
            result = self.push("HEAD~1:refs/heads/main")
            self.assertEqual(result.returncode, 0, result.output)

    def test_a_private_repo_pushes_a_personal_address(self):
        self.public_repo("pre-commit-private")
        self.made_by("COMMITTER", "Pat Example", MINE, "commit", "-q", "--allow-empty", "-m", "work")
        result = self.push("main")
        self.assertEqual(result.returncode, 0, result.output)
        self.assertIn("Gate 4 not needed", result.output)
