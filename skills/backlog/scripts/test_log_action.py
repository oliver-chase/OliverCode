"""Test the action logger with an injected gh runner. No network and no gh.
Run: python3 -m unittest discover -p "test_*.py"   (from this folder)
"""
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# A machine's global git settings, such as a global core.hooksPath, must not reach the temp repos these tests commit in.
# OLIVERCODE_LOCAL_CONFIG keeps a test from reading the machine's real olivercode.local.json (agent_loop reads engineBranch from it).
os.environ.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "OLIVERCODE_LOCAL_CONFIG": os.devnull})

import log_action as la  # noqa: E402


def setUpModule():
    """Every test here gets a temporary OLIVERCODE_HOME, so a GitHub hold in the owner's real home (gh-limit.json) cannot refuse them (#2511)."""
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home.name})
    patch.start()
    unittest.addModuleCleanup(patch.stop)


ARGS = ["--repo", "o/r", "--story", "53", "--agent", "builder-1", "--role", "builder",
        "--commit", "abc1234", "--files", "4", "--result", "tests pass"]
BUILDER_ARGS = ["--repo", "o/r", "--story", "5", "--agent", "b", "--role", "builder", "--commit", "abc1234", "--files", "1", "--result", "ok"]


def access(args, push=True):
    """The reply to the read of the account's push access (#1744), or None for any other call."""
    if len(args) == 1 and re.fullmatch(r"repos/[^/]+/[^/]+", args[0]):
        return subprocess.CompletedProcess(args, 0, json.dumps({"permissions": {"push": push}}), "")
    return None


class Recorder:
    def __init__(self, returncode=0, stdout="https://example.invalid/c/1\n", stderr=""):
        self.calls = []
        self.reply = subprocess.CompletedProcess([], returncode, stdout, stderr)

    def __call__(self, args):
        if reply := access(args):
            return reply
        self.calls.append(args)
        return self.reply


def run(argv, runner, names=None, pushed=lambda commit, root: None):
    out, err = io.StringIO(), io.StringIO()
    code = la.main(argv, runner=runner, out=out, err=err, pushed=pushed, names=names, names_story=lambda commit, story, root: None)
    return code, out.getvalue(), err.getvalue()


def checkout(folder, owner, name, origin=""):
    """The backlog config naming OWNER/NAME in a fresh git repo at FOLDER, whose origin is ORIGIN when one is given."""
    subprocess.run(["git", "init", "-q", folder], check=True)
    if origin:
        subprocess.run(["git", "-C", folder, "remote", "add", "origin", origin], check=True)
    cfg = Path(folder) / "docs" / "backlog-config.json"
    cfg.parent.mkdir()
    cfg.write_text(json.dumps({"repoOwner": owner, "repoName": name}))
    return cfg


GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t" + chr(64) + "t.test",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t" + chr(64) + "t.test"}


def repo(path, bare=False, branch="main"):
    """A git repo at PATH on BRANCH, bare when BARE, with the test identity."""
    subprocess.run(["git", "init", "-q", *(["--bare"] if bare else []), "-b", branch, str(path)], check=True, env=GIT_ENV)
    return path


def remote_and_work(tmp, branch):
    """A bare remote whose default branch is BRANCH and a clone of it; returns the clone's path and a git runner."""
    def git(*a, cwd=tmp):
        return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, env=GIT_ENV, check=True).stdout.strip()
    remote, work = repo(os.path.join(tmp, "remote"), bare=True, branch=branch), os.path.join(tmp, "work")
    subprocess.run(["git", "clone", "-q", remote, work], check=True, capture_output=True, env=GIT_ENV)
    return work, git


class OwnRepoOnly(unittest.TestCase):
    """A comment goes only to the repo the config's checkout comes from and the account can push to (#1744)."""

    def post(self, origin, reply=None, repo=()):
        """(exit code, stderr, the calls made) of a builder entry for o/r from a checkout whose origin is ORIGIN."""
        reply = reply or access(["repos/o/r"])
        calls = []

        def runner(args):
            calls.append(args)
            return reply if access(args) else subprocess.CompletedProcess(args, 0, "https://example.invalid/c/1\n", "")
        with tempfile.TemporaryDirectory() as tmp:
            where = ["--config", str(checkout(tmp, "o", "r", origin))]
            argv = [a for a in ARGS if a not in ("--repo", "o/r")] + (list(repo) or where)
            code, _, err = run(argv, runner)
        return code, err, calls

    def test_another_origin_or_none_posts_nothing(self):
        for origin, said in (("git@github.com:me/r.git", "origin is me/r, not o/r"), ("", "has no origin")):
            with self.subTest(origin=origin):
                code, err, calls = self.post(origin)
                self.assertEqual((1, 1, []), (code, len(err.splitlines()), calls), err)
                self.assertIn(said, err)

    def test_a_repo_the_account_cannot_push_to_gets_no_comment_and_the_line_says_to_repoint_origin(self):
        code, err, calls = self.post("https://github.com/o/r.git", access(["repos/o/r"], push=False))
        self.assertEqual((1, 1, [["repos/o/r"]]), (code, len(err.splitlines()), calls), err)
        self.assertIn("point origin at your own repo", err)

    def test_a_reply_with_no_permissions_or_a_failed_read_posts_nothing(self):
        reply = lambda code, out, err="": subprocess.CompletedProcess([], code, out, err)
        cases = (
            ("cannot push to o/r", reply(0, "{}")),
            ("could not be read: HTTP 502", reply(1, "", "HTTP 502")),
            ("push access to o/r could not be read", reply(0, "not JSON")),
        )
        for said, bad_reply in cases:
            with self.subTest(said=said):
                code, err, calls = self.post("https://github.com/o/r", bad_reply)
                self.assertEqual((1, 1, [["repos/o/r"]]), (code, len(err.splitlines()), calls), err)
                self.assertIn(said, err)

    def test_a_held_rest_share_reads_and_posts_nothing(self):
        with mock.patch.object(la.gh_budget, "refusal", return_value="GitHub's rate limit was hit"):
            code, err, calls = self.post("https://github.com/o/r")
            self.assertEqual((1, 1, []), (code, len(err.splitlines()), calls), err)
            self.assertIn("could not be read: GitHub's rate limit was hit", err)

    def test_repo_with_no_config_checks_push_access_only(self):
        self.assertEqual(0, self.post("", repo=("--repo", "o/r"))[0])
        code, err, calls = self.post("", access(["repos/o/r"], push=False), repo=("--repo", "o/r"))
        self.assertEqual((1, 1, [["repos/o/r"]]), (code, len(err.splitlines()), calls), err)
        self.assertIn("cannot push to o/r", err)


class LogAction(unittest.TestCase):
    def test_a_close_names_its_own_commit(self):
        """#1011: a commit whose message lacks #N for the story is refused, and one that names it posts."""
        with tempfile.TemporaryDirectory() as tmp:
            who = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t", "GIT_AUTHOR_EMAIL": "t-at-test", "GIT_COMMITTER_EMAIL": "t-at-test"}
            git = lambda *a: subprocess.run(["git", "-C", tmp, *a], capture_output=True, text=True, check=True, env=who)
            git("init", "-q")
            git("commit", "--allow-empty", "-qm", "Fix the other thing (#6)")
            other = git("rev-parse", "HEAD").stdout.strip()
            git("commit", "--allow-empty", "-qm", "Fix this thing (#5)")
            mine = git("rev-parse", "HEAD").stdout.strip()
            self.assertIn("does not name #5", la.commit_names_story(other, 5, tmp))
            self.assertIsNone(la.commit_names_story(mine, 5, tmp))
        out, err = io.StringIO(), io.StringIO()
        code = la.main(BUILDER_ARGS, runner=Recorder(), out=out, err=err, pushed=lambda c, r: None, names_story=lambda c, s, r: "commit abc1234 does not name #5 in its message")
        self.assertEqual(2, code)
        self.assertIn("does not name #5", err.getvalue())

    def test_a_comment_naming_another_repo_is_refused_before_the_post_in_any_repo(self):
        rec = Recorder()
        argv = ["--repo", "o/OliverCode", "--story", "5", "--agent", "b", "--role", "builder", "--commit", "abc1234",
                "--files", "1", "--result", "synced zz-example-repo"]
        code, _, err = run(argv, rec, names=["zz-example-repo"])
        self.assertEqual((1, []), (code, rec.calls))
        self.assertIn("another repo", err)
        self.assertNotIn("zz-example-repo", err)
        argv[1] = "o/r"
        self.assertEqual(1, run(argv, rec, names=["zz-example-repo"])[0])
        self.assertEqual(0, run(argv, rec, names=["other"])[0])

    def test_bad_input_exits_two_and_posts_nothing(self):
        rec = Recorder()
        bad_commit = [a if a != "abc1234" else "not-a-hash" for a in ARGS]
        no_repo = [a for a in ARGS if a not in ("--repo", "o/r")]
        claim_with_agent = ["--repo", "o/r", "--story", "9", "--check-claim", "--agent", "x"]
        claim_with_commit = ["--repo", "o/r", "--story", "9", "--check-claim",
                              "--commit", "abc1234"]
        claim_with_result = ["--repo", "o/r", "--story", "9", "--check-claim", "--result", "ok"]
        for argv in (bad_commit, no_repo, claim_with_agent, claim_with_commit, claim_with_result):
            with self.subTest(argv=argv):
                self.assertEqual(2, run(argv, rec)[0])
        self.assertEqual([], rec.calls)


class WritesAreCounted(unittest.TestCase):
    """#1693: the shared gh runner records each write it sends, less the one the session guard counted outside the drain's lane."""

    def setUp(self):
        self.home = Path(os.environ["OLIVERCODE_HOME"])
        (self.home / "gh-writes.json").unlink(missing_ok=True)  # each test counts its own writes
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_GH_LANE": ""}))
        self.enterContext(mock.patch.object(la, "_guard_write_used", False))
        self.sent = self.enterContext(mock.patch.object(la.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "u", "")))

    def stamps(self):
        path = self.home / "gh-writes.json"
        return json.loads(path.read_text()) if path.exists() else []

    def send(self, writes):
        la.gh_api(["repos/o/r/issues/5/comments?per_page=100", "--paginate"])  # a read
        for _ in range(writes):
            la.post_comment("o/r", 5, "x")

    def test_a_sessions_record_holds_the_number_sent(self):
        la.gh_budget.reserve_write()  # the guard's one write for the command
        self.send(3)
        self.assertEqual(3, len(self.stamps()))

    def test_at_the_cap_or_the_drains_share_a_write_is_sent_and_recorded(self):
        for lane, seeded, writes in (("", [time.time() - 120] * 250, 2), ("drain", [int(time.time()) - 120] * 150, 1)):
            with self.subTest(lane=lane), mock.patch.dict(os.environ, {"OLIVERCODE_GH_LANE": lane}):
                (self.home / "gh-writes.json").write_text(json.dumps(seeded))
                self.sent.reset_mock()
                self.send(writes)
                # the session's run leaves out the guard's one of its two writes, and the drain's records its one
                self.assertEqual((writes + 1, len(seeded) + 1), (self.sent.call_count, len(self.stamps())))


class ClaimRace(unittest.TestCase):
    def test_only_the_earliest_claim_builds(self):
        comments = []
        lock = threading.Lock()

        def runner(args):
            if reply := access(args):
                return reply
            with lock:
                if "-f" in args:
                    comments.append(args[2].removeprefix("body="))
                    return subprocess.CompletedProcess([], 0, "https://example.invalid/c\n", "")
                return subprocess.CompletedProcess([], 0, "".join(json.dumps({"body": b, "author_association": "OWNER"}) + "\n" for b in comments), "")

        codes = {}

        def claim(name):
            def go():
                codes[name] = la.main(["--repo", "o/r", "--story", "9", "--agent", name, "--role", "claim"], runner=runner,
                                      out=mock.MagicMock(), err=mock.MagicMock())
            return go
        threads = [threading.Thread(target=claim(name)) for name in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([0, 1], sorted(codes.values()))


class CommitPushed(unittest.TestCase):
    """commit_pushed reads the remote branches that hold a commit."""

    def test_a_commit_on_the_engine_branch_counts_as_pushed_only_for_an_engine_checkout(self):
        """#1330: a story closes on staging; a commit on no remote branch is still refused."""
        with tempfile.TemporaryDirectory() as tmp:
            work, git = remote_and_work(tmp, "main")
            git("commit", "-q", "--allow-empty", "-m", "one", cwd=work)
            git("push", "-q", "origin", "HEAD:main", cwd=work)
            git("commit", "-q", "--allow-empty", "-m", "two", cwd=work)
            git("push", "-q", "origin", "HEAD:staging", cwd=work)
            staged = git("rev-parse", "HEAD", cwd=work)
            git("commit", "-q", "--allow-empty", "-m", "three", cwd=work)
            git("fetch", "-q", "origin", cwd=work)
            loop = la.agent_loop
            with unittest.mock.patch.object(loop, "setting", return_value="staging"), unittest.mock.patch.object(loop, "is_engine_repo", return_value=True):
                self.assertIsNone(la.commit_pushed(staged, work))
            with unittest.mock.patch.object(loop, "setting", return_value="staging"), unittest.mock.patch.object(loop, "is_engine_repo", return_value=False):
                self.assertIn("push it first", la.commit_pushed(staged, work))
