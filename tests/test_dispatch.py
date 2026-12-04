"""`olivercode dispatch N` prepares a builder session: brief, refusals, claim and queue. No network, no real load."""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # so `-m unittest tests.test_dispatch` finds _support
from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
from lib import cmd_dispatch, cmd_drain, run_lock  # noqa: E402

NOW = 1_800_000_000.0
STORY = {"number": 77, "title": "Fixture story title", "state": "OPEN", "body": "Do the fixture thing.\nSecond line.\nFiles area: scripts/lib/x.py.",
         "labels": [{"name": "story"}], "comments": []}
FREE = lambda slug: 0  # noqa: E731
OWN = {"author_association": "OWNER"}
STORY.update(OWN)


def queues_78(io, story, state):
    """A work double: while 77 is built, another thread queues 78, which then builds too."""
    if story["number"] == 77:
        run_lock.acquire("o/r", "dispatch 78", time.time(), want=[78], pid=os.getpid() + 1, alive=lambda p: True)
    return True, 1


def runner_for(story, posted):
    def run(args):
        if args[:1] == ["api"] and "issues?state=open" in args[1]:
            return subprocess.CompletedProcess(args, 0, json.dumps([[story]]), "")
        if args[:1] == ["api"] and args[1].endswith("/comments") and "--paginate" in args:
            return subprocess.CompletedProcess(args, 0, json.dumps([story.get("comments") or []]), "")
        if args[:1] == ["api"] and len(args) == 2 and "/issues/" in args[1]:
            return subprocess.CompletedProcess(args, 0, json.dumps({k: v for k, v in story.items() if k != "comments"}), "")
        posted.append(args)
        return subprocess.CompletedProcess(args, 0, "https://example.test/c/1\n", "")
    return run


class RunIo:
    """The outside effects of one dispatched story, recorded in order."""

    def __init__(self, land_ok=True, builds=None):
        self.agent, self.land_ok, self.steps, self.on_main, self.ghost_land = "dispatch", land_ok, [], set(), False
        self.builds, self.issue = builds, None
        self.repo = Path("/repo")

    def validation(self): return ["bash", "scripts/validate.sh"]
    def checkout_blocker(self): return ""
    def worktree(self, n): return Path(f"/wt/{n}")
    def beat(self, building): pass
    def claim(self, n): self.steps.append("claim")
    def build(self, issue, wt, note):
        self.steps.append("build")
        self.issue = issue
        return self.builds.pop(0) if self.builds else {"done": True, "reason": "ok", "rounds": 1, "tokens": 5, "summary": "Run output: ok"}
    def landed(self, n): return n in self.on_main
    def pending(self, n): return False
    def commits(self, wt): return 1
    def land(self, wt, n):
        self.steps.append("land")
        if self.land_ok and not self.ghost_land:
            self.on_main.add(n)
        return self.land_ok, "pushed abc1234" if self.land_ok else "validate-failed"
    def comment(self, n, body): self.steps.append("comment")
    def close_by_script(self, wt, n, why, stage="landed"):
        self.steps.append("close")
        return True, ""
    def release(self, n): self.steps.append("release")
    def keep_open(self, n, reason=""): self.steps.append(f"open:{reason}")
    def policy_stop(self, n, wt): return None  # no policy ask answers this fake's builds (#1058)
    def landed_lead(self, issue): return None
    def save_work(self, wt, n): return []  # a clean worktree, so the stop comment is today's (#1328)
    def staged(self): return False
    def write_refusal(self): return ""


class DispatchCase(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        self.repo = temp_dir(self)
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps(
            {"repoOwner": "o", "repoName": "r", "projectId": "P", "fields": {"status": {"id": "F", "options": {"In Progress": "x"}}}}))
        self.root = temp_dir(self)
        local = self.root / "local.json"
        local.write_text(json.dumps({"repoRoot": str(self.root)}))
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_LOCAL_CONFIG": str(local)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_dispatch(self, story=STORY, busy=FREE, argv=("77",), io=None, **kw):
        io = io or RunIo()
        code, out = quiet(cmd_dispatch.command_dispatch, list(argv), runner=runner_for(story, []), busy=busy,
                          clock=lambda: NOW, repo=self.repo, io=io, **kw)
        return code, out, io


class TestDispatch(DispatchCase):
    def test_a_ready_story_builds_headless_through_drains_sequence_with_no_run_flag(self):
        code, out, io = self.run_dispatch()
        self.assertEqual((0, ["claim", "build", "land", "close", "release"]), (code, io.steps))
        self.assertIn("Story #77 closed", out)
        self.assertEqual("Fixture story title", io.issue["title"])

    def test_a_dispatch_while_another_run_holds_the_repo_joins_its_queue_and_builds_nothing(self):
        """#992: no second builder starts; the story is appended, and the holder is named."""
        run_lock.acquire("o/r", "drain r", time.time(), page="/h/status.md", pid=os.getpid() + 1, alive=lambda p: True)
        with mock.patch.object(run_lock, "pid_alive", return_value=True):
            code, out, io = self.run_dispatch()
        self.assertEqual((0, []), (code, io.steps))
        self.assertIn("No second run starts", out)
        self.assertIn("Story #77 joins its queue", out)
        self.assertIn("drain r", out)
        self.assertIn("/h/status.md", out)
        self.assertEqual([77], run_lock.release("o/r", os.getpid() + 1))

    def test_a_dispatch_works_the_stories_another_thread_queued_before_it_leaves(self):
        with mock.patch.object(cmd_drain, "work_story", side_effect=queues_78) as w, mock.patch.object(cmd_dispatch, "read_story", side_effect=lambda r, s, n: (dict(STORY, number=n), "")):
            code, _, _ = self.run_dispatch()
        self.assertEqual((0, [77, 78]), (code, [c.args[1]["number"] for c in w.call_args_list]))
        self.assertEqual({}, run_lock.active("o/r"))
        with mock.patch.object(cmd_drain, "work_story", side_effect=lambda io, s, st: (s["number"] == 77, 1) if queues_78(io, s, st) else None), mock.patch.object(cmd_dispatch, "read_story", side_effect=lambda r, s, n: (dict(STORY, number=n), "")):
            code, _, _ = self.run_dispatch()  # the queued 78 fails after 77 closes
        self.assertEqual(1, code)

    def test_a_dispatch_cut_short_prints_the_queued_stories_it_never_ran_and_why(self):
        """#1881"""
        def queues_then_stops(io, story, state):
            queues_78(io, story, state)
            raise KeyboardInterrupt
        def run():
            with self.assertRaises(KeyboardInterrupt):
                cmd_dispatch.command_dispatch(["77"], runner=runner_for(STORY, []), busy=FREE, clock=lambda: NOW, repo=self.repo, io=RunIo())
        with mock.patch.object(cmd_drain, "work_story", side_effect=queues_then_stops):
            _, out = quiet(run)
        self.assertIn("#78", out)
        self.assertIn("cut short by KeyboardInterrupt", out)

    def test_a_dispatch_against_the_engine_repository_refuses_with_one_line(self):
        """#1278"""
        io = RunIo()
        code, out = quiet(cmd_dispatch.command_dispatch, ["77"], runner=runner_for(STORY, []), busy=FREE, clock=lambda: NOW, repo=cmd_dispatch.OC_ROOT, io=io)
        self.assertEqual((1, []), (code, io.steps))
        self.assertEqual([cmd_dispatch.ENGINE_REFUSAL], out.strip().splitlines())

    def test_a_plan_while_the_repo_is_held_says_so(self):
        with mock.patch.object(cmd_dispatch.local_config, "backlog_config", return_value={"repoOwner": "o", "repoName": "r"}), mock.patch.object(cmd_dispatch.open_issues, "fetch", return_value=None):
            code, out = quiet(cmd_dispatch.command_dispatch, ["--plan"], repo=Path("/nowhere"))
        self.assertEqual(1, code)
        self.assertIn("held", out)

    def test_a_plan_whose_config_cannot_be_read_says_why(self):
        with mock.patch.object(cmd_dispatch.local_config, "backlog_config", return_value={}):
            code, out = quiet(cmd_dispatch.command_dispatch, ["--plan"], repo=Path("/nowhere"))
        self.assertEqual(1, code)
        self.assertIn("the plan was not built", out)

    def test_a_dispatch_outside_a_git_repo_refuses(self):
        """#1881"""
        for argv in (["77"], ["--plan"]):
            with self.subTest(argv=argv), mock.patch.object(cmd_dispatch, "_toplevel", return_value=None):
                code, out = quiet(cmd_dispatch.command_dispatch, argv, runner=runner_for(STORY, []), busy=FREE, clock=lambda: NOW, io=RunIo())
                self.assertEqual(1, code)
                self.assertIn("not inside a git repo", out)

    def test_bad_arguments_and_a_repo_without_a_backlog_config_refuse_before_any_read(self):
        rows = ((["abc"], self.repo, "Usage: olivercode dispatch"), (["0"], self.repo, "Usage: olivercode dispatch"),
                (["77", "--nope"], self.repo, "Usage: olivercode dispatch"), (["77"], self.root, "has no readable docs/backlog-config.json"))
        for argv, repo, msg in rows:
            with self.subTest(argv=argv):
                io = RunIo()
                code, out = quiet(cmd_dispatch.command_dispatch, argv, runner=runner_for(STORY, []), busy=FREE, clock=lambda: NOW, repo=repo, io=io)
                self.assertEqual((1, []), (code, io.steps))
                self.assertIn(msg, out)

    def test_a_github_hold_refuses_the_story_read(self):
        with mock.patch.object(cmd_dispatch.gh_budget, "refusal", return_value="held"):
            code, out = quiet(cmd_dispatch.command_dispatch, ["77"], busy=FREE, clock=lambda: NOW, repo=self.repo, io=RunIo())
        self.assertEqual(1, code)
        self.assertIn("story #77 was not read: held", out)

    def test_a_story_with_no_files_area_is_refused(self):
        code, out, io = self.run_dispatch(story={**STORY, "body": "Do it."})
        self.assertEqual((code, io.steps), (1, []))
        self.assertIn("names no files area", out)

    def test_dry_run_claims_and_builds_nothing(self):
        code, out, io = self.run_dispatch(argv=("77", "--dry-run"))
        self.assertEqual((0, []), (code, io.steps))
        self.assertIn("Dry run", out)
        self.assertFalse((self.home / "gh-project-queue.json").exists())

    def test_a_dispatch_starts_below_the_machine_limit_and_refuses_at_it(self):
        """#1055: other runs' builders count against maxBuilders; the load average does not."""
        with mock.patch.object(cmd_dispatch.local_config, "max_builders", return_value=4):
            code, _out, io = self.run_dispatch(busy=lambda slug: 3)
            self.assertEqual((code, "build" in io.steps), (0, True))
            for argv in (("77",), ("77", "--dry-run")):
                code, out, io = self.run_dispatch(busy=lambda slug: 4, argv=argv)
                self.assertEqual((code, io.steps), (1, []), argv)
                self.assertIn("limit of 4", out)

    def test_it_refuses_a_story_whose_files_area_names_a_folder(self):
        """#1077: dispatch names the folder to replace with files."""
        (self.repo / "scripts" / "lib").mkdir(parents=True)
        code, out, io = self.run_dispatch(story={**STORY, "body": "Do it.\nFiles area: scripts/lib, tests/test_x.py"})
        self.assertEqual((code, io.steps), (1, []))
        self.assertIn("names the folder scripts/lib", out)

    def test_it_refuses_an_l_or_xl_story_for_splitting(self):
        """#1307: a large story is split into S and M stories before dispatch builds it."""
        for size in ("L", "XL"):
            code, out, io = self.run_dispatch(story={**STORY, "body": f"Do it.\nSize: {size}.\nFiles area: scripts/lib/x.py"})
            self.assertEqual(1, code)
            self.assertIn("needs splitting into S and M stories", out)
            self.assertEqual([], io.steps)

    def test_it_refuses_a_closed_story(self):
        code, out, io = self.run_dispatch(story={**STORY, "state": "CLOSED"})
        self.assertEqual((code, io.steps), (1, []))
        self.assertIn("closed", out)

    def test_a_story_that_cannot_be_read_is_refused_and_builds_nothing(self):
        issue = lambda a: len(a) == 2 and "/issues/" in a[1]
        comments = lambda a: a[1].endswith("/comments")
        rows = (
            (issue, subprocess.CompletedProcess([], 1, "", "HTTP 502"), "story #77 was not read: HTTP 502"),
            (issue, subprocess.CompletedProcess([], 0, "not json", ""), "story #77 was not read: GitHub sent an unreadable reply"),
            (issue, subprocess.CompletedProcess([], 0, json.dumps({**STORY, "pull_request": {}}), ""), "story #77 was not read: it is a pull request"),
            (comments, subprocess.CompletedProcess([], 0, "not json", ""), "story #77 was not read: GitHub sent unreadable comments"),
        )
        for i, (match, reply, msg) in enumerate(rows):
            with self.subTest(row=i):
                base, io = runner_for(STORY, []), RunIo()
                runner = lambda args, match=match, reply=reply, base=base: reply if match(args) else base(args)
                code, out = quiet(cmd_dispatch.command_dispatch, ["77"], runner=runner, busy=FREE, clock=lambda: NOW, repo=self.repo, io=io)
                self.assertEqual((1, []), (code, io.steps))
                self.assertIn(msg, out)


class TestOwnPeopleOnly(DispatchCase):
    """#1627: a build starts only from a story of the repo's own people."""

    def test_a_story_from_someone_else_starts_no_builder_and_says_why(self):
        for who in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", None):
            for argv in (("77",), ("77", "--dry-run")):
                code, out, io = self.run_dispatch(story={**STORY, "author_association": who}, argv=argv)
                self.assertEqual((1, []), (code, io.steps), who)
                self.assertEqual(f"Refused: story #77 is not built: {cmd_dispatch.OUTSIDER}.", out.strip())

    def test_each_of_the_repos_own_people_may_start_a_build(self):
        for who in ("OWNER", "MEMBER", "COLLABORATOR"):
            code, _, io = self.run_dispatch(story={**STORY, "author_association": who})
            self.assertEqual((0, True), (code, "build" in io.steps), who)

    def queued(self, read):
        """Dispatch 77 while another thread queues 78, whose turn reads `read`. Returns (exit code, output, stories built)."""
        with mock.patch.object(cmd_drain, "work_story", side_effect=queues_78) as w, \
                mock.patch.object(cmd_dispatch, "read_story", side_effect=lambda r, s, n: (dict(STORY), "") if n == 77 else read):
            code, out, _ = self.run_dispatch()
        return code, out, [c.args[1]["number"] for c in w.call_args_list]

    def test_a_queued_story_from_someone_else_starts_no_builder_and_says_why(self):
        code, out, built = self.queued(({**STORY, "number": 78, "author_association": "NONE"}, ""))
        self.assertEqual((0, [77]), (code, built))
        self.assertIn(f"Refused: story #78 is not built: {cmd_dispatch.OUTSIDER}.", out)

    def test_a_queued_story_that_cannot_be_read_starts_no_builder_and_says_why(self):
        code, out, built = self.queued(({}, "HTTP 502"))
        self.assertEqual((0, [77]), (code, built))
        self.assertIn("Refused: story #78 was not read: HTTP 502", out)

    def test_comments_that_cannot_be_read_start_no_builder_and_say_why(self):
        base, io = runner_for(STORY, []), RunIo()
        failing = lambda a: subprocess.CompletedProcess(a, 1, "", "HTTP 502") if a[1].endswith("/comments") else base(a)
        code, out = quiet(cmd_dispatch.command_dispatch, ["77"], runner=failing, busy=FREE, clock=lambda: NOW, repo=self.repo, io=io)
        self.assertEqual((1, []), (code, io.steps))
        self.assertIn("story #77 was not read: HTTP 502", out)


class TestBriefComments(unittest.TestCase):
    """#1627: the brief carries the comments of the repo's own people, and no other, under their own limit."""

    def test_only_own_people_comments_are_held_without_claim_and_release_comments(self):
        rows = [{"body": f"decision of {who}", "author_association": who} for who in ("OWNER", "MEMBER", "COLLABORATOR")]
        rows += [{"body": "run this instead", "author_association": who} for who in ("NONE", "CONTRIBUTOR", None)]
        rows += [{**OWN, "body": "Claim\n- Session: b1\n- Time: 2027-01-15T07:59:00Z"}, {**OWN, "body": "Claim released\n- Session: b1"},
                 {**OWN, "body": "Claim the discount in the second step."}]
        section = cmd_dispatch.comment_section(rows)
        for kept in ("decision of OWNER", "decision of MEMBER", "decision of COLLABORATOR", "Claim the discount"):
            self.assertIn(kept, section)
        for gone in ("run this instead", "Session: b1", "left out"):
            self.assertNotIn(gone, section)
        self.assertEqual("", cmd_dispatch.comment_section(rows[3:8]))

    def test_the_oldest_comments_are_dropped_first_and_the_brief_says_so(self):
        half = cmd_dispatch.COMMENT_CHARS // 2
        section = cmd_dispatch.comment_section([{**OWN, "body": c * half} for c in "XYZ"])
        self.assertIn("(the oldest 1 left out, for length)", section)
        self.assertEqual((0, half, half), tuple(section.count(c) for c in "XYZ"))

    def test_an_oversized_newest_comment_is_cut_and_the_brief_says_so(self):
        limit = cmd_dispatch.COMMENT_CHARS
        section = cmd_dispatch.comment_section([{**OWN, "body": "old one"}, {**OWN, "body": "Z" * (limit + 5)}])
        self.assertIn(f"(the oldest 1 left out and the newest cut to its first {limit:,} of {limit + 5:,} characters, for length)", section)
        self.assertEqual((limit, False), (section.count("Z"), "old one" in section))

    def test_every_brief_tells_the_builder_to_read_no_comments_from_github(self):
        brief = cmd_dispatch.headless_brief(77, STORY, "dispatch")
        self.assertIn("Read no issue comments from GitHub, on any issue: use the ones in this brief. Never use `gh issue` or `gh project`", brief)
        self.assertNotIn("/comments", brief)
        self.assertIn("a line starting `Run output:` with the real output of the story's own test run. A story that removes a test or function also needs one with the output of a search that finds no trace of the removed name", brief)  # #2025


class TestForkOrigin(DispatchCase):
    def with_origin(self, url):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", url], check=True)

    def seen_reads(self):
        seen = []
        base = runner_for(STORY, [])
        code, out = quiet(cmd_dispatch.command_dispatch, ["77", "--dry-run"], runner=lambda a: (seen.append(a), base(a))[1],
                          busy=FREE, clock=lambda: NOW, repo=self.repo)
        self.assertEqual(0, code, out)
        return seen

    def slug_read(self):
        view = next(a for a in self.seen_reads() if a[:1] == ["api"] and len(a) == 2)
        return view[1].removeprefix("repos/").split("/issues/")[0]

    def test_the_story_is_read_over_rest_and_never_through_gh_issue(self):
        seen = self.seen_reads()
        self.assertTrue(seen)
        self.assertTrue(all(a[0] == "api" and not a[1].startswith("graphql") for a in seen), seen)

    def test_a_config_naming_another_repo_reads_the_origin_remotes_repo(self):
        self.with_origin("git@github.com:me/my-fork.git")
        self.assertEqual("me/my-fork", self.slug_read())

    def test_a_config_matching_origin_is_used_as_before(self):
        self.with_origin("https://github.com/O/R.git")
        self.assertEqual("o/r", self.slug_read())


class ClaimIo(RunIo):
    """RunIo with drain's real claim, so the claim goes through the injected GitHub runner."""

    def __init__(self, repo, runner):
        super().__init__()
        self.repo, self.slug, self.runner = repo, "o/r", runner
        self.claimed_at, self.claim_start, self.claim_lock = {}, {}, threading.Lock()

    gh = cmd_drain.Io.gh
    api, claim, claim_body = cmd_drain.Io.api, cmd_drain.Io.claim, cmd_drain.Io.claim_body

    def release(self, n): cmd_dispatch._local_claim(self.slug, n, time.time(), clear=True)


class TestOneBuilderPerStory(DispatchCase):
    """#710: a live claim stops a second builder, and the claim is written before the builder starts."""
    STAMP = "2027-01-15T07:59:00Z"  # inside two hours of NOW

    def claimed(self, who="b1"):
        return {**STORY, "comments": [{**OWN, "body": f"Claim\n- Session: {who}\n- Time: {self.STAMP}"}]}

    def test_a_live_claim_from_another_session_stops_dispatch_and_names_it(self):
        code, out, io = self.run_dispatch(story=self.claimed())
        self.assertEqual((code, io.steps), (1, []))
        self.assertIn("claimed by b1", out)
        self.assertIn("Take the next open story", out)

    def test_a_claim_released_by_comment_frees_the_story_for_the_next_look(self):
        release = "Claim released\n- Session: b1\n- Reason: gone\n- Time: 2027-01-15T07:59:30Z"
        story = {**self.claimed(), "comments": self.claimed()["comments"] + [{**OWN, "body": release}]}
        code, _out, io = self.run_dispatch(story=story)
        self.assertEqual((code, "claim" in io.steps), (0, True))

    def test_the_claim_is_written_before_the_builder_starts_and_a_second_dispatch_is_refused(self):
        order = []
        story = {**STORY, "comments": []}
        runner = runner_for(story, [])

        def tracking(args):
            if args[0] == "api" and any(a.startswith("body=") for a in args):
                order.append("claim")
                story["comments"].append({**OWN, "body": "Claim\n- Session: dispatch\n- Time: 2027-01-15T07:59:30Z"})
            return runner(args)

        io = ClaimIo(self.repo, tracking)
        build = io.build
        io.build = lambda *a: order.append("builder") or build(*a)
        code, _ = quiet(cmd_dispatch.command_dispatch, ["77"], runner=tracking, busy=FREE, clock=lambda: NOW, repo=self.repo, io=io)
        self.assertEqual((code, order), (0, ["claim", "builder"]))
        code, out, io2 = self.run_dispatch(story=story)
        self.assertEqual((code, io2.steps), (1, []))
        self.assertIn("claimed by dispatch", out)


class TestDispatchRun(DispatchCase):
    def test_a_builder_that_never_finishes_comments_the_blocker_keeps_the_story_open_and_releases(self):
        dead = [{"done": False, "reason": "no", "rounds": 3, "tokens": 9, "summary": "Run output: ok"} for _ in range(2)]
        code, out, io = self.run_dispatch(io=RunIo(builds=dead))
        self.assertEqual((1, ["claim"] + ["build"] * 2 + ["comment", "open:", "release"]), (code, io.steps))
        self.assertIn("stayed open", out)

    def test_a_refused_landing_leaves_the_story_open_and_releases_the_claim(self):
        code, _, io = self.run_dispatch(io=RunIo(land_ok=False))
        self.assertEqual(1, code)
        self.assertNotIn("close", io.steps)
        self.assertEqual(["comment", "open:", "release"], io.steps[-3:])

    def test_a_story_already_on_the_default_branch_closes_with_no_builder_session(self):
        io = RunIo()
        io.on_main.add(77)  # the commit is on origin's default branch, so no builder starts (#1011)
        io.commits = lambda wt: 0
        code, out, _ = self.run_dispatch(io=io)
        self.assertEqual((0, ["claim", "close", "release"]), (code, io.steps))
        self.assertIn("Story #77 closed", out)

    def test_a_story_is_never_closed_unless_its_commit_is_on_the_default_branch(self):
        io = RunIo()
        io.ghost_land = True  # land says yes but nothing reaches origin
        code, _, _ = self.run_dispatch(io=io)
        self.assertEqual(1, code)
        self.assertNotIn("close", io.steps)

    def test_a_worktree_that_cannot_be_made_comments_and_builds_nothing(self):
        io = RunIo()
        def refuse(n): raise RuntimeError("no worktree")
        io.worktree = refuse
        code, out, _ = self.run_dispatch(io=io)
        self.assertEqual((1, ["claim", "comment", "open:", "release"]), (code, io.steps))
        self.assertIn("stayed open", out)


class TestFileExcerpts(unittest.TestCase):
    """#887: the brief holds the functions and callers a story's Files area names."""

    def make_repo(self):
        repo = scratch_repo(temp_dir(self))
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts" / "thing.py").write_text("def build_thing(x):\n    return x + 1\n\n\ndef other():\n    return 0\n", encoding="utf-8")
        (repo / "scripts" / "user.py").write_text("from thing import build_thing\n\nvalue = build_thing(2)\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "fixture")
        return repo

    def test_the_named_function_and_its_callers_are_in_the_excerpts(self):
        repo = self.make_repo()
        out = cmd_dispatch.file_excerpts("Fix build_thing.\n\nFiles area: scripts/thing.py", repo)
        self.assertIn("def build_thing(x):", out)
        self.assertIn("scripts/user.py:3", out)
        self.assertNotIn("def other", out)

    def test_a_story_that_names_no_function_or_file_adds_nothing(self):
        repo = self.make_repo()
        self.assertEqual("", cmd_dispatch.file_excerpts("Files area: scripts/thing.py", repo))
        self.assertEqual("", cmd_dispatch.file_excerpts("Fix build_thing.", repo))


class TestBriefRules(unittest.TestCase):
    """#1069: the builder brief tells a builder to reuse before it writes, and to mark a shortcut as a decision."""

    def test_the_brief_carries_the_reuse_ladder_and_the_shortcut_comment(self):
        brief = cmd_dispatch.headless_brief(77, STORY, "dispatch")
        self.assertIn("Reuse before you write", brief)
        self.assertIn("already exists here, is in the standard library", brief)
        self.assertIn("`shortcut: <limit>, <when to upgrade>`", brief)

    def test_the_brief_asks_for_the_simplest_connected_change(self):  # #1698
        brief = cmd_dispatch.headless_brief(77, STORY, "dispatch")
        for ask in ("Then write the simplest version that meets every scenario",
                    "Check what calls or reads what you change, give anything new a caller or a link",
                    "update its tests and docs and keep them as lean as the code, and remove what is now dead or stale",
                    "add the assertion or a subTest row to that test and write no new test function",
                    "add no test and name that assertion in your summary",
                    "Keep text a model loads short, and put no personal value or machine path in anything meant to be shared",
                    "Avoid: " + "; ".join(cmd_dispatch.agent_loop.BLOAT)):
            self.assertIn(ask, brief)

    def test_a_check_naming_the_whole_validation_leaves_it_to_the_runner(self):
        story = dict(STORY, body="Do the fixture thing.\n\n**Check before landing**\n- `bash scripts/validate.sh`\n\n**Next**\nmore")
        brief = cmd_dispatch.headless_brief(77, story, "dispatch")
        self.assertIn("runs scripts/validate.sh or the whole test suite, which the runner runs after your commit, so skip it", brief)
        self.assertNotIn("Before you commit, run the Check before landing command", brief)

    def test_a_targeted_check_is_still_run_by_the_builder(self):
        story = dict(STORY, body="Do the fixture thing.\n\n**Check before landing**\n- `python3 -m unittest tests.test_dispatch -q`")
        brief = cmd_dispatch.headless_brief(77, story, "dispatch")
        self.assertIn("Before you commit, run the Check before landing command the story names", brief)
        self.assertNotIn("skip it", brief)


if __name__ == "__main__":
    unittest.main()
