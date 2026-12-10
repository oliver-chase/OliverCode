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
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

# A machine's global git settings, such as a global core.hooksPath, must not reach the temp repos these tests commit in.
# OLIVERCODE_LOCAL_CONFIG keeps a test from reading the machine's real olivercode.local.json (agent_loop reads engineBranch from it).
os.environ.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "OLIVERCODE_LOCAL_CONFIG": os.devnull})

import complete_story as cs  # noqa: E402
import log_action  # noqa: E402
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

    def refused(self, said, calls_made, *post, **kw):
        code, err, calls = self.post(*post, **kw)
        self.assertEqual((1, 1, calls_made), (code, len(err.splitlines()), calls), err)
        self.assertIn(said, err)

    def test_another_origin_or_none_posts_nothing(self):
        self.refused("origin is me/r, not o/r", [], "git@github.com:me/r.git")
        self.refused("has no origin", [], "")

    def test_a_repo_the_account_cannot_push_to_gets_no_comment_and_the_line_says_to_repoint_origin(self):
        self.refused("point origin at your own repo", [["repos/o/r"]], "https://github.com/o/r.git", access(["repos/o/r"], push=False))

    def test_a_reply_with_no_permissions_or_a_failed_read_posts_nothing(self):
        reply = lambda code, out, err="": subprocess.CompletedProcess([], code, out, err)
        self.refused("cannot push to o/r", [["repos/o/r"]], "https://github.com/o/r", reply(0, "{}"))
        self.refused("could not be read: HTTP 502", [["repos/o/r"]], "https://github.com/o/r", reply(1, "", "HTTP 502"))
        self.refused("push access to o/r could not be read", [["repos/o/r"]], "https://github.com/o/r", reply(0, "not JSON"))

    def test_a_held_rest_share_reads_and_posts_nothing(self):
        with mock.patch.object(la.gh_budget, "refusal", return_value="GitHub's rate limit was hit"):
            self.refused("could not be read: GitHub's rate limit was hit", [], "https://github.com/o/r")

    def test_the_users_own_repo_posts_whatever_the_host_form_and_letter_case(self):
        for origin in ("https://github.com/O/R.git", "git@github.com:o/r.git", "ssh://github.com/o/r", "git@github-work:o/r.git"):
            with self.subTest(origin=origin):
                code, err, calls = self.post(origin)
                self.assertEqual((0, "", "repos/o/r/issues/53/comments"), (code, err, calls[-1][0]))

    def test_repo_with_no_config_checks_push_access_only(self):
        self.assertEqual(0, self.post("", repo=("--repo", "o/r"))[0])
        self.refused("cannot push to o/r", [["repos/o/r"]], "", access(["repos/o/r"], push=False), repo=("--repo", "o/r"))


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
            self.assertIn("does not name #5", la.commit_names_story(mine, 55, tmp))
            self.assertIsNone(la.commit_names_story(mine, 5, tmp))
        out, err = io.StringIO(), io.StringIO()
        code = la.main(BUILDER_ARGS, runner=Recorder(), out=out, err=err, pushed=lambda c, r: None, names_story=lambda c, s, r: "commit abc1234 does not name #5 in its message")
        self.assertEqual(2, code)
        self.assertIn("does not name #5", err.getvalue())

    def test_a_builder_entry_for_an_unpushed_commit_is_refused_and_a_pushed_one_posts(self):
        posted = []
        runner = lambda a: access(a) or (posted.append(a), subprocess.CompletedProcess([], 0, "https://x/1", ""))[1]
        code, _, err = run(BUILDER_ARGS, runner, pushed=lambda commit, root: f"commit {commit} is not on origin/main; push it first")
        self.assertEqual((2, []), (code, posted))
        self.assertIn("not on origin/main", err)
        self.assertEqual(0, run(BUILDER_ARGS, runner)[0])
        self.assertEqual(1, len(posted))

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

    def test_the_comment_names_agent_role_commit_files_and_result(self):
        body = la.build_comment("builder-1", "builder", "abc1234", 4, "tests pass")
        for part in ("Agent: builder-1", "Role: builder", "Commit: abc1234",
                     "Files changed: 4", "Result: tests pass"):
            self.assertIn(part, body)

    def test_posting_calls_the_issue_comments_endpoint(self):
        rec = Recorder()
        code, out, _ = run(ARGS, rec)
        self.assertEqual(0, code)
        self.assertEqual("repos/o/r/issues/53/comments", rec.calls[0][0])
        self.assertTrue(any(a.startswith("body=Agent action") for a in rec.calls[0]))
        self.assertIn("o/r#53", out)

    def test_dry_run_prints_the_comment_and_calls_nothing(self):
        rec = Recorder()
        code, out, _ = run(ARGS + ["--dry-run"], rec)
        self.assertEqual(0, code)
        self.assertEqual([], rec.calls)
        self.assertIn("- Role: builder", out)

    def test_a_failed_post_exits_one_and_says_so(self):
        code, _, err = run(ARGS, Recorder(returncode=1, stderr="HTTP 404"))
        self.assertEqual(1, code)
        self.assertIn("not posted", err)
        self.assertIn("HTTP 404", err)

    def test_the_repo_comes_from_the_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = checkout(tmp, "own", "name", "https://github.com/own/name.git")
            argv = [a for a in ARGS if a not in ("--repo", "o/r")] + ["--config", str(cfg)]
            rec, roots = Recorder(), []
            self.assertEqual(0, run(argv, rec, pushed=lambda c, root: roots.append(root))[0])
            self.assertEqual("repos/own/name/issues/53/comments", rec.calls[0][0])
            self.assertEqual([Path(tmp).resolve()], roots, "the commit is read in the config's checkout")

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

    def test_agent_from_commit_takes_the_commit_author(self):
        pre = ["--repo", "o/r", "--story", "5", "--role", "builder", "--commit", "abc1234",
               "--files", "1", "--result", "ok", "--agent-from-commit", "--dry-run"]
        out = io.StringIO()
        self.assertEqual(0, la.main(pre, out=out, git=lambda commit, root: "Dana"))
        self.assertIn("- Agent: Dana", out.getvalue())
        self.assertEqual(2, la.main(pre, out=out, err=io.StringIO(), git=lambda commit, root: ""))
        self.assertEqual(2, la.main(pre + ["--agent", "x"], out=out, err=io.StringIO(), git=lambda c, r: "D"))

    def test_a_claim_comment_names_the_session_and_the_time(self):
        posted = []

        def rec(args):  # a post is kept, and the reread returns it as the one claim
            if reply := access(args):
                return reply
            if "-f" in args:
                posted.append(args)
                return subprocess.CompletedProcess([], 0, "https://example.invalid/c/1\n", "")
            body = posted[-1][2].removeprefix("body=")
            return subprocess.CompletedProcess([], 0, json.dumps({"body": body, "author_association": "OWNER"}) + "\n", "")
        base = ["--repo", "o/r", "--story", "9", "--agent", "sess-a", "--role", "claim"]
        self.assertEqual(0, run(base, rec)[0])
        body = posted[0][2]
        self.assertRegex(body, r"^body=Claim\n- Session: sess-a\n- Time: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        with self.assertRaises(SystemExit):
            run(["--repo", "o/r", "--story", "9", "--role", "claim"], rec)

    def test_claim_status_reads_the_comments(self):
        now = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)

        def status(*bodies, at=now):
            lines = "\n".join(json.dumps({"body": b, "author_association": "OWNER"}) for b in bodies)
            return la.claim_status("o/r", 9, Recorder(stdout=lines), now=at)

        old, new, refresh = (la.build_claim(n, datetime(2026, 11, 17, h, m, tzinfo=timezone.utc)) for n, h, m in (("a", 8, 0), ("b", 11, 0), ("a", 11, 30)))
        self.assertEqual("claimed by b at 2026-11-17T11:00:00Z", status(old, new))  # a dead claim is replaced
        self.assertTrue(status(new, refresh).startswith("claimed by b"))
        self.assertEqual("claimed by a at 2026-11-17T11:30:00Z", status(old, refresh))  # a refresh stands

        claim = la.build_claim("sess-a", datetime(2026, 11, 17, 11, 0, tzinfo=timezone.utc))
        self.assertEqual("claimed by sess-a at 2026-11-17T11:00:00Z", status("hello", claim))
        later = datetime(2026, 11, 17, 13, 1, tzinfo=timezone.utc)
        self.assertEqual("free", status(claim, at=later))
        self.assertEqual("free", status("hello"))
        self.assertEqual("free", status("Claim\n- Session: sess-a\n- Time: 2026-13-45T99:00:00Z"))
        built = la.build_comment("sess-a", "builder", "abc1234", 2, "ok")
        self.assertEqual("free", status(claim, built))
        code, out, _ = run(["--repo", "o/r", "--story", "9", "--check-claim"], Recorder(stdout=""))
        self.assertEqual((0, "free\n"), (code, out))
        self.assertEqual(1, run(["--repo", "o/r", "--story", "9", "--check-claim"], Recorder(returncode=1))[0])

    def checked(self, *rows):
        """What --check-claim prints for (body, author_association) comments stamped now."""
        lines = "\n".join(json.dumps({"body": b, "author_association": who}) for b, who in rows)
        rec = Recorder(stdout=lines)
        code, out, _ = run(["--repo", "o/r", "--story", "9", "--check-claim"], rec)
        self.assertEqual(0, code)
        self.assertIn(".[] | {body, author_association}", rec.calls[0])
        return out.strip()

    def test_only_a_claim_by_the_repos_own_people_counts(self):  # #1629
        claim = la.build_claim("sess-a", datetime.now(timezone.utc))
        for who in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(who=who):
                self.assertTrue(self.checked((claim, who)).startswith("claimed by sess-a at "))
        for who in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", None):  # a bot is one of these
            with self.subTest(who=who):
                self.assertEqual("free", self.checked((claim, who)))

    def test_an_outside_comment_neither_frees_nor_takes_a_claim(self):  # #1629
        claim = la.build_claim("sess-a", datetime.now(timezone.utc))
        for later in ("Claim released\n- Session: sess-a", la.build_comment("x", "builder", "abc1234", 1, "ok"),
                      la.build_claim("outsider", datetime.now(timezone.utc))):
            with self.subTest(later=later):
                self.assertTrue(self.checked((claim, "OWNER"), (later, "NONE")).startswith("claimed by sess-a at "))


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

    def test_in_the_drains_lane_every_write_is_recorded_in_its_share(self):
        os.environ["OLIVERCODE_GH_LANE"] = "drain"
        self.send(3)
        self.assertEqual([int] * 3, [type(t) for t in self.stamps()])

    def test_a_sessions_record_holds_the_number_sent(self):
        la.gh_budget.reserve_write()  # the guard's one write for the command
        self.send(3)
        self.assertEqual(3, len(self.stamps()))

    def test_a_run_that_only_reads_records_nothing_and_leaves_the_guards_write_for_its_first_write(self):
        self.send(0)
        self.assertEqual(([], False), (self.stamps(), la._guard_write_used))
        self.assertEqual(la.GH_TIMEOUT, self.sent.call_args.kwargs["timeout"])  # #2435: a hung call fails, and the run goes on
        self.sent.side_effect = subprocess.TimeoutExpired("gh", la.GH_TIMEOUT)
        self.assertEqual(1, la.gh_api(["repos/o/r"]).returncode)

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

    def test_commit_pushed_reads_the_remote_branches_that_contain_the_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            work, git = remote_and_work(tmp, "main")
            git("commit", "-q", "--allow-empty", "-m", "one", cwd=work)
            git("push", "-q", "origin", "HEAD:main", cwd=work)
            pushed = git("rev-parse", "HEAD", cwd=work)
            git("commit", "-q", "--allow-empty", "-m", "two", cwd=work)
            local = git("rev-parse", "HEAD", cwd=work)
            git("fetch", "-q", "origin", cwd=work)
            self.assertIsNone(cs.commit_pushed(pushed, work))
            self.assertIn("push it first", cs.commit_pushed(local, work))
            self.assertIn("not in this checkout", cs.commit_pushed("0" * 40, work))

    def test_a_commit_on_a_master_default_branch_counts_as_pushed(self):
        with tempfile.TemporaryDirectory() as tmp:
            work, git = remote_and_work(tmp, "master")
            git("commit", "-q", "--allow-empty", "-m", "one", cwd=work)
            git("push", "-q", "origin", "HEAD:master", cwd=work)
            git("fetch", "-q", "origin", cwd=work)
            git("remote", "set-head", "origin", "master", cwd=work)
            self.assertIsNone(cs.commit_pushed(git("rev-parse", "HEAD", cwd=work), work))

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
            local = git("rev-parse", "HEAD", cwd=work)
            git("fetch", "-q", "origin", cwd=work)
            loop = log_action.agent_loop
            with unittest.mock.patch.object(loop, "setting", return_value="staging"), unittest.mock.patch.object(loop, "is_engine_repo", return_value=True):
                self.assertIsNone(cs.commit_pushed(staged, work))
                self.assertIn("push it first", cs.commit_pushed(local, work))
            with unittest.mock.patch.object(loop, "setting", return_value="staging"), unittest.mock.patch.object(loop, "is_engine_repo", return_value=False):
                self.assertIn("push it first", cs.commit_pushed(staged, work))
