"""Size and Priority, the filing fit check, the repeated-blocker report, the intake write counts and own-repo-only filing (#1275)."""

import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from _support import access, commit_paths, git, git_env, quiet, recorded_writes, scratch_repo, temp_dir, write_files  # noqa: E402

from lib import backlog_setup, board_api, failure_log, intake, maintain, owner_queue  # noqa: E402
import batch_project  # noqa: E402
from check_story_format import check_body  # noqa: E402


class TestSizeAndPriority(unittest.TestCase):
    def test_the_stated_lines_win_and_the_body_length_sizes_the_rest(self):
        for read, story, want in (
                (intake.size_of, {"body": "Priority: P1. Size: S. Work type: Story."}, "S"), (intake.size_of, {"body": "short"}, "XS"),
                (intake.size_of, {"body": "x" * 5000}, "XL"), (intake.priority_of, {"body": "Priority: P1. Size: S."}, "P1"),
                (intake.priority_of, {"title": "A leaked secret", "body": ""}, "P0"), (intake.priority_of, {"title": "The run is broken", "body": ""}, "P1"),
                (intake.priority_of, {"title": "Add a flag", "body": ""}, "P2"),  # #1867: the line wins over the word, the lowest line too, and a bold line reads
                (intake.priority_of, {"title": "security", "body": "Given a security leak\n\nPriority: P2. Size: S."}, "P2"),
                (intake.priority_of, {"title": "security", "body": "Given a security leak\n\nPriority: P3. Size: S."}, "P3"),
                (intake.priority_of, {"title": "x", "body": "**Priority:** P1. Size: S."}, "P1"),
                (intake.read_kind, {"title": "x", "body": "Our goal is to grow weekly signups."}, "roles"),
                (intake.read_kind, {"title": "x", "body": "So that the team sees a better outcome for new users."}, "roles"),
                (intake.read_kind, {"title": "x", "body": "Set up a new repo for the mobile app."}, "roles"),
                (intake.read_kind, {"title": "x", "body": "How should the cache be designed for the new jobs?"}, "roles"),
                (intake.read_kind, {"title": "x", "body": "Fix the typo in the README and fix the broken link and fix the title."}, "roles"),
                (intake.read_kind, {"title": "Fix the typo", "body": "Fix the typo in the README."}, "")):
            with self.subTest(story=story):
                self.assertEqual(want, read(story))


def _own_origin(case):
    """Every checkout's origin reads as o/r, OliverCode's own as its real one, so a test of what bug intake files is not refused (#1744)."""
    real = backlog_setup.origin_owner_name
    case.enterContext(mock.patch.object(backlog_setup, "origin_owner_name", lambda where: real(where) if Path(where) == intake.OC_ROOT else ("o", "r")))


def _commit(repo, files, message):
    write_files(repo, {rel: "x\n" for rel in files})
    commit_paths(repo, message)


def _origin_and_clone(case, files, branch="main"):
    """A bare origin whose `branch` holds `files`, a seed that pushes to it, and a clone made from it: (origin, seed, clone)."""
    base = temp_dir(case, resolve=True)
    origin = scratch_repo(base / "origin.git", bare=True, branch=branch)
    seed = scratch_repo(base / "seed", branch=branch)
    _commit(seed, files, "seed")
    git(seed, "push", "-q", str(origin), branch)
    git(base, "clone", "-q", str(origin), str(base / "clone"))
    return origin, seed, base / "clone"


def _maintainer_home(case):
    """A temporary OliverCode home whose local settings name a staging engine branch, so nothing else keeps a fork out (#1744): (home, settings)."""
    home = temp_dir(case)
    settings = home / "local.json"
    settings.write_text('{"engineBranch": "staging"}')
    case.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home), "OLIVERCODE_FAILURE_LOG": str(home / "failures.log"),
                                                   "OLIVERCODE_LOCAL_CONFIG": str(settings)}))
    return home, settings


class TestFit(unittest.TestCase):
    def test_an_overlapping_open_story_gets_one_related_line_and_a_repeat_keeps_one(self):
        stories = {7: {"body": "Files area: scripts/lib/intake.py"}}
        _, _, clone = _origin_and_clone(self, ["scripts/lib/intake.py"])
        once, _ = intake.fit("Files area: scripts/lib/intake.py\n", "New", stories, clone)
        twice, _ = intake.fit(once, "New", stories, clone)
        self.assertEqual("Related: #7 (Files area overlaps)", once.splitlines()[-1])
        self.assertEqual(once, twice)

    def test_the_story_map_keeps_its_shape_and_a_hold_raises(self):
        row = {"number": 4, "title": "t", "body": "b", "labels": [{"name": "x"}], "state": "open"}
        with mock.patch.object(intake.open_issues, "fetch", return_value=[row]):
            self.assertEqual({4: {"number": 4, "title": "t", "body": "b", "labels": ["x"]}}, intake.open_stories("o/r"))
        with mock.patch.object(intake.open_issues, "fetch", return_value=None):
            self.assertRaisesRegex(RuntimeError, "held", intake.open_stories, "o/r")

    def test_board_fit_reads_a_forks_local_overlay_for_its_repo(self):  # #2489
        _, _, clone = _origin_and_clone(self, ["scripts/lib/intake.py"])
        (clone / "docs").mkdir()
        (clone / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "upstream", "repoName": "OliverCode"}))
        (clone / "docs" / "backlog-config.local.json").write_text(json.dumps({"repoOwner": "fork"}))
        body = clone / "body.md"
        body.write_text("Files area: scripts/lib/intake.py\n", encoding="utf-8")
        with mock.patch.object(intake.open_issues, "fetch", return_value=[]) as fetch:
            code, _ = quiet(intake.command_fit, [str(body), "--title", "New", "--config", str(clone / "docs" / "backlog-config.json")])
        self.assertEqual(0, code)
        fetch.assert_called_once_with("fork/OliverCode")

    def test_files_area_reads_each_form_of_path_and_in_area_takes_the_listed_ones_and_every_test_file(self):  # #1680, #1748
        spaced = "Operations Vault/01 - Skills/scripts/validate.sh"
        for text, want in (("Files area: .env.example, .github/workflows/ci.yml\n", [".env.example", ".github/workflows/ci.yml"]),  # dot paths keep their dot
                           ("Files area: `.env.example`, [.github/workflows/ci.yml], (.env).\n", [".env.example", ".github/workflows/ci.yml", ".env"]),
                           (f"Files area: `{spaced}`, README.md\n", [spaced, "README.md"]),  # a backticked path with spaces is one entry
                           ("Files area: a.py, b/c.py; d.md\n", ["a.py", "b/c.py", "d.md"])):
            with self.subTest(text=text):
                self.assertEqual(want, intake.files_area(text))
        # a test file never counts as scope creep: a module's test often has another name (cmd_status.py is tested in test_status.py) or covers a neighbour
        # (the weakened-test check still guards it), and an unlisted code file is outside
        area = ["scripts/lib/cmd_status.py", "skills/audit/scripts/check_report.py", "scripts/hooks/early-stop-guard.py"]
        for path, held, want in ((spaced, [spaced, "README.md"], True), ("Operations Vault/other.sh", [spaced, "README.md"], False),
                                 *((p, area, True) for p in ("tests/test_status.py", "tests/test_limits.py", "skills/audit/scripts/test_check_report.py",
                                                             "skills/backlog/scripts/test_board_hygiene.py", "tests/test_early_stop_guard.py", "scripts/lib/cmd_status.py",
                                                             "src/test/java/FooTest.java", "spec/foo_spec.rb", "Tests/FooTests.cs", "tests/FooTest.php")),
                                 *((p, area, False) for p in ("scripts/lib/cmd_health.py", "tests/maintain.py", "skills/backlog/SKILL.md"))):
            self.assertEqual(want, intake.in_area(path, held), path)

    def test_the_fit_check_prints_each_finding_with_the_ref_it_read(self):  # #1680, #1687, #2450
        def cloned(files, then=lambda *_: None, origin=True):
            def build(case):
                if origin:
                    made, seed, clone = _origin_and_clone(case, files)
                    then(case, made, seed, clone)
                    return clone
                repo = scratch_repo(temp_dir(case, resolve=True) / "local", branch="main")  # no origin: the local branch is read
                if files:
                    _commit(repo, files, "local")
                return repo
            return build

        def mapped(case, origin, seed, clone):
            (clone / "docs").mkdir()
            (clone / "docs" / "SYSTEM-MAP.md").write_text("| Folder | What it does |\n|---|---|\n| scripts/lib | The engine |\n", encoding="utf-8")

        def pushed(case, origin, seed, clone):  # origin gained new.py; the clone's origin/main has not fetched it
            _commit(seed, ["new.py"], "new")
            git(seed, "push", "-q", str(origin), "main")
            case.assertNotEqual(0, git(clone, "cat-file", "-e", "origin/main:new.py", check=False).returncode)

        def gone(case, origin, seed, clone):
            git(clone, "remote", "set-url", "origin", str(origin.parent / "gone.git"))

        for name, build, body, want in (
                ("a path not on origin main and not created, then the modules beside the Creates line", cloned(["a.py"]),
                 "Files area: a.py, b.py, c.py, word\nCreates: c.py\n", [("names b.py", "origin/main"), ("New: module a.py",)]),
                ("a folder's system map row", cloned(["scripts/lib/intake.py"], mapped), "Files area: scripts/lib/intake.py\n",
                 [("New: SYSTEM-MAP | scripts/lib | The engine |",)]),
                ("a dot file the origin holds", cloned([".env.example"]), "Files area: .env.example\n", []),
                ("a dot file the origin holds without its dot", cloned(["env.example"]), "Files area: .env.example\n", [("names .env.example",)]),
                ("an old origin copy is fetched before it is read", cloned(["a.py"], pushed), "Files area: new.py\n", []),
                ("a failed fetch reads the last copy and says so", cloned(["a.py", "c.py"], gone), "Files area: c.py\n", [("may be old",)]),
                ("no origin copy reads the local branch", cloned(["a.py"], origin=False), "Files area: a.py, b.py\n", [("names b.py", "not on main")]),
                ("no copy of the branch", cloned([], origin=False), "Files area: a.py\n", [("did not run",)])):
            with self.subTest(name):
                _, lines = intake.fit(body, "New", {}, build(self))
                self.assertEqual(len(want), len(lines), lines)
                for line, parts in zip(lines, want):
                    for part in parts:
                        self.assertIn(part, line)

    def test_an_engine_branch_reads_origins_copy_of_that_branch(self):  # #1687
        origin, seed, clone = _origin_and_clone(self, ["a.py"])
        git(seed, "checkout", "-qb", "staging")
        _commit(seed, ["scripts/lib/cmd_headsdown.py"], "staging")
        git(seed, "push", "-q", str(origin), "staging")
        engine = lambda key, *a, **k: "staging" if key == "engineBranch" else None
        with mock.patch("lib.local_config.setting", engine), mock.patch("lib.gitfiles.is_engine_repo", return_value=True):
            _, lines = intake.fit("Files area: scripts/lib/cmd_headsdown.py, nope.py\n", "New", {}, clone)
        self.assertEqual(1, len(lines))
        self.assertIn("names nope.py", lines[0])
        self.assertIn("origin/staging", lines[0])


class TestRepeatedBlockers(unittest.TestCase):
    """A blocker the failure log holds three times is reported, two are not, and nothing is filed, commented or remembered (#1275)."""

    def setUp(self):
        home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home), "OLIVERCODE_FAILURE_LOG": str(home / "failures.log")}))
        self.home = home

    def test_three_entries_are_reported_and_two_are_not(self):
        for _ in range(2):
            failure_log.record("gate 4", "land interrupted", "r")
        self.assertEqual([], intake.repeated_blockers())
        failure_log.record("gate 4", "land interrupted", "r")
        with mock.patch("subprocess.run") as gh:
            lines = intake.repeated_blockers()
        self.assertEqual(1, len(lines))
        self.assertIn("gate 4: land interrupted blocked 3 times", lines[0])
        gh.assert_not_called()
        self.assertFalse((self.home / "blocker-seen.json").exists())

    def test_a_repeat_a_day_old_or_from_a_guard_the_tree_no_longer_has_is_quiet(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")  # just past the 24-hour cutoff, so a moved cutoff fails
        for repeats in ({("gate 4", "land interrupted"): [old] * 8}, {("gone_guard", "x"): ["t1", "t2", "t3"]}):
            self.assertEqual([], intake.repeated_blockers(repeats))


class TestFailedCiRun(unittest.TestCase):
    def test_a_pull_request_run_is_skipped_and_the_older_runs_are_judged(self):  # #1630
        def failed(rows, runs):
            listed = [{"id": n, "event": event, "conclusion": result} for n, (event, result) in enumerate(rows)]
            gh = lambda args: mock.Mock(returncode=0, stdout=json.dumps({"workflow_runs": listed}))
            return intake.failed_ci_run("o/r", gh, runs=runs).get("id")
        for event in ("pull_request", "pull_request_target", "schedule"):
            with self.subTest(event=event):
                self.assertIsNone(failed([(event, "failure"), ("push", "success")], 1))  # bug intake
                self.assertEqual(1, failed([(event, "success"), ("push", "failure")], 1))
                self.assertIsNone(failed([(event, "failure"), ("push", "failure"), ("push", "success")], 2))  # the drain
                self.assertEqual(1, failed([(event, "failure"), ("push", "failure"), ("push", "failure")], 2))
                self.assertIsNone(failed([(event, "failure")], 1))


class TestIntakeWritesAreCounted(unittest.TestCase):
    """#1693: each write bug intake or repair filing sends through gh_api is recorded, never refused, and a read records nothing."""

    def setUp(self):
        self.home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_GH_LANE": ""}))
        self.sent = self.enterContext(mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout='{"number": 7, "state": "open"}', stderr="")))

    def test_a_create_a_reopen_and_a_comment_each_record_one_write_and_a_read_none(self):
        self.assertEqual("open", board_api.epic_state("o/r", 5))
        self.assertEqual([], recorded_writes(self.home))
        with mock.patch.object(board_api, "backlog_config", return_value={}), mock.patch("batch_project.with_queue"):
            self.assertEqual(7, board_api.file_story("o/r", Path("."), "t", "b", board_api.gh_api))
        self.assertEqual(1, len(recorded_writes(self.home)))
        board_api.gh_api(["-X", "PATCH", "repos/o/r/issues/7", "-f", "state=open"])
        self.assertEqual(2, len(recorded_writes(self.home)))
        board_api.gh_api(["-X", "POST", "repos/o/r/issues/7/comments", "-f", "body=This failure came back"])
        self.assertEqual(3, len(recorded_writes(self.home)))

    def test_a_write_is_recorded_in_the_lane_the_environment_names(self):
        (self.home / "gh-writes.json").write_text(json.dumps({"v": 1, "t": [int(time.time()) - 120] * 150}))  # the drain's share is spent, and the write is still sent
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_LANE": "drain"}):
            board_api.gh_api(["repos/o/r/issues/7/comments", "-f", "body=x"])
        self.assertEqual((1, [int] * 151), (self.sent.call_count, [type(t) for t in recorded_writes(self.home)]))


class TestOwnRepoOnly(unittest.TestCase):
    """Maintain sends an issue only to the repo its checkout comes from and the account can push to (#1744)."""

    def setUp(self):
        _maintainer_home(self)
        self.root = temp_dir(self, resolve=True) / "r"
        (self.root / "docs").mkdir(parents=True)
        self.config = self.root / "docs" / "backlog-config.json"
        self.config.write_text(json.dumps({"repoOwner": "o", "repoName": "r", "errorEpic": 5}))
        scratch_repo(self.root, branch="main")
        self.calls = []

    def origin(self, url):
        git(self.root, "remote", "add", "origin", url)

    def filed(self, may=access):
        """(problems, stderr, the issues sent) of one maintain run over red CI whose line no open story carries, whose read of the account's access MAY answers."""
        runs = {"workflow_runs": [{"id": 9, "event": "push", "conclusion": "failure", "html_url": "u"}]}

        def gh(args, lane=""):
            self.calls.append(args)
            if reply := may(args):
                return reply
            if args[0].endswith("/runs/9/jobs"):
                return mock.Mock(returncode=0, stdout=json.dumps({"jobs": [{"id": 3, "conclusion": "failure"}]}), stderr="")
            if args[0].endswith("/jobs/3/logs"):
                return mock.Mock(returncode=0, stdout="FAIL: test_x\n", stderr="")
            body = runs if "actions/runs" in args[0] else {"number": 77, "state": "open"}
            return mock.Mock(returncode=0, stdout=json.dumps(body), stderr="")

        with mock.patch.object(maintain, "OC_ROOT", self.root), mock.patch.object(maintain.board_api, "gh_api", gh), \
                mock.patch.object(maintain.intake.open_issues, "fetch", return_value=[]), mock.patch("batch_project.with_queue"), \
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
            found = maintain.check_engine_failures(True)
        return found, err.getvalue(), [c for c in self.calls if "POST" in c or "PATCH" in c]

    def test_a_fork_a_copied_config_a_repo_without_push_access_or_an_unread_access_sends_and_records_nothing(self):
        config = str(self.config)
        unread = lambda args: subprocess.CompletedProcess(args, 1, "", "HTTP 502") if access(args) else None
        for origin, said, may, read in (
                ("git@github.com:me/r.git", (config, "`olivercode backlog-setup --apply`", "me/r"), access, []),  # a fork set as maintainer
                (None, ("has no origin",), access, []), ("https://github.com/me/other.git", ("origin is me/other, not o/r",), access, []),
                ("https://github.com/o/r.git", ("cannot push to o/r", "point origin at your own repo"), lambda args: access(args, push=False), [["repos/o/r"]]),
                ("https://github.com/o/r.git", ("push access to o/r could not be read: HTTP 502",), unread, [["repos/o/r"]])):
            with self.subTest(origin=origin, said=said):
                git(self.root, "remote", "remove", "origin", check=False)
                if origin:
                    git(self.root, "remote", "add", "origin", origin)
                self.calls.clear()
                found, err, sent = self.filed(may)
                self.assertEqual(([], 1, read), (sent, len(err.splitlines()), [c for c in self.calls if not c[0].startswith("repos/o/r/")]), err)
                self.assertIn("no story was filed", found[0].text)
                for part in said:
                    self.assertIn(part, err)

    def test_the_users_own_repo_files_after_one_read_of_its_access(self):
        self.origin("ssh://github.com/O/R.git")
        failure_log.record("hook-crash", "guard: ValueError()", "r")  # a crash of the last day is one owner line beside the P0
        found, err, sent = self.filed()
        self.assertEqual(("", 1, ["hook-crash", "ci"]), (err, len(sent), [p.step for p in found]))
        self.assertEqual([], maintain.check_engine_failures(False))
        self.assertIn("Priority: P0", " ".join(sent[0]))  # one P0, with the failing line
        self.assertIn("FAIL: test_x", " ".join(sent[0]))
        self.assertEqual(1, self.calls.count(["repos/o/r"]))

    def test_a_repair_story_or_first_run_gap_is_refused_without_push_access(self):
        self.origin("https://github.com/o/r.git")
        for push, expected in ((False, ("o/r", 5, "refused")), (True, ("o/r", 5, "open"))):
            gh = lambda args, push=push: access(args, push) or mock.Mock(returncode=0, stdout='{"state": "open"}', stderr="")
            with self.subTest(push=push), mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
                self.assertEqual(expected, board_api.epic_of(self.root, self.root, gh, asked={}))
                self.assertEqual(not push, "cannot push" in err.getvalue())


if __name__ == "__main__":
    unittest.main()
