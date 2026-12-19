"""Size and Priority, the filing fit check, the repeated-blocker report, the intake write counts, own-repo-only intake and bug intake, which file a story (#1275)."""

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

from lib import backlog_setup, board_api, bug_intake, failure_log, intake, owner_queue, slowdowns  # noqa: E402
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


def _intake_patches(case, opened, cfg=None):
    """The open issues OPENED, the backlog config CFG (the usual one unless given), its check and the CI candidate one bug intake run reads, entered on CASE (#2239)."""
    for module in (intake, bug_intake):  # each imports open_issues to fetch open stories
        case.enterContext(mock.patch.object(module.open_issues, "fetch", return_value=opened))
    for module in (intake, bug_intake, board_api):  # each looks backlog_config up in its own module
        case.enterContext(mock.patch.object(module, "backlog_config", return_value=cfg or {"repoOwner": "o", "repoName": "r", "errorEpic": 5}))
    case.enterContext(mock.patch.object(bug_intake, "has_backlog_config", return_value=True))
    case.enterContext(mock.patch.object(bug_intake, "ci_candidate", return_value=None))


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


BODY = ("Title: Fix the crash\n**As the owner**, I want the crash fixed, so that drain goes on.\n\n```gherkin\nFeature: x\n  Scenario: y\n    Given a\n    When b\n    Then c\n```\n\n"
        "Root cause: scripts/lib/a.py:1\n\nExisting coverage checked: grep.\n\nFit: reuses scripts/lib/a.py.\n\nSize: S. Work type: Story.\n\nFiles area: scripts/lib/a.py\n")


class TestBugIntake(unittest.TestCase):
    def setUp(self):
        self.home, self.settings = _maintainer_home(self)  # a test of a user's install rewrites the settings
        _own_origin(self)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(scratch_repo(temp_dir(self, resolve=True) / "checkout", branch="main"))  # "." is this folder, so no test reads the real checkout's origin, branch or docs
        self.calls, self.prompts, self.bodies = [], [], []

    def stop(self, reason, at="2999-01-01T00:00:00Z", repo=""):
        with open(self.home / "run-log.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"story": "story-9", "repo": repo, "stage": "stopped", "reason": reason, "at": at}) + "\n")

    def prime(self):
        self.run_bugs("")
        self.stop("Close refused: no commit")

    def gh(self, args):
        if reply := access(args):
            return reply
        if args[0].startswith("repos/o/r/issues/") and "POST" not in args:  # the errorEpic's own read: open unless a test says otherwise
            return mock.Mock(returncode=0, stdout=json.dumps({"number": 5, "state": "open"}), stderr="")
        self.calls.append(args)
        out = {"number": 50 + len(self.calls)} if "POST" in args and any(a.endswith("/issues") for a in args) else {}
        return mock.Mock(returncode=0, stdout=json.dumps(out), stderr="")

    def epic_gh(self, reply):
        """A gh whose read of the errorEpic gets REPLY, and whose other calls are self.gh."""
        def gh(args):
            return reply if args[0] == "repos/o/r/issues/5" else self.gh(args)
        return gh

    def run_bugs(self, answer, opened=None, cfg=None, say=lambda *_: None, gh=None, root=Path(".")):
        """One intake run whose reader answers ANSWER, or each of ANSWER's replies in turn when it is a list."""
        replies = iter(answer) if isinstance(answer, list) else None
        def read(task, *a, **k):
            self.prompts.append((task, k))
            text = next(replies) if replies else answer
            parsed, _ = bug_intake.parse(text)
            return {"verdict": "none" if parsed is None else bug_intake.verdict_word(parsed), "text": text}
        _intake_patches(self, opened or [], cfg)
        with mock.patch.object(bug_intake, "file_story", side_effect=lambda slug, root, t, b, gh, **_: self.bodies.append(b) or 77):
            return bug_intake.bugs(root, gh=gh or self.gh, read=read, say=say)

    def test_a_user_install_reads_and_files_nothing_for_an_olivercode_checkout_or_a_bug_saved_for_it(self):  # #1596
        self.settings.write_text("{}")
        self.stop("Close refused: no commit")
        with mock.patch.object(intake.agent_loop, "is_engine_repo", return_value=True):  # the working folder stands for another checkout of OliverCode's repo, by its origin
            for root in (intake.OC_ROOT, Path(".")):
                self.assertEqual(0, self.run_bugs("BUG\n" + BODY, root=root))
        held = {"verdict": "bug", "title": "t", "body": BODY, "repo": str(intake.OC_ROOT)}
        bug_intake.seen_path().write_text(json.dumps({"created": failure_log.stamp(), "seen": {"held": held}}))
        self.assertEqual(0, self.run_bugs("", root=temp_dir(self)))
        self.assertEqual(([], [], []), (self.prompts, self.bodies, self.calls))

    def test_a_user_install_files_its_own_repos_faults_and_none_of_olivercodes(self):  # #1596
        self.settings.write_text("{}")
        app = temp_dir(self)
        self.run_bugs("", root=app)
        self.stop("Drain blocked: the worker crashed with ValueError()", repo=app.name)
        self.stop("Drain blocked: the landing queue crashed with x.", repo=app.name)
        failure_log.record("hook-crash", "guard: ValueError()", app.name)
        self.assertEqual(0, self.run_bugs("BUG\n" + BODY, root=app))
        self.assertEqual([], self.prompts)
        self.stop("Close refused: engine", repo=app.name)
        own = BODY.replace("scripts/lib/a.py:1", "scripts/lib/intake.py:1")
        for _ in range(2):  # the reader places it in OliverCode's code: read once, filed nowhere
            self.assertEqual(0, self.run_bugs("BUG\n" + own, root=app))
        self.assertEqual((1, [], []), (len(self.prompts), self.bodies, self.calls))
        self.stop("Close refused: the repo's own script failed", repo=app.name)
        self.assertEqual(1, self.run_bugs("BUG\n" + BODY, root=app))

    def test_a_crash_a_fatal_stop_or_a_refused_close_is_a_candidate_and_three_stories_refused_for_one_kind_are_one(self):
        rows = [{"stage": "stopped", "reason": r} for r in ("Drain blocked: the worker crashed with ValueError()", "Drain blocked: the landing queue crashed with x.",
                                                            "Close refused: no commit", "Drain blocked: The model finished, but nothing checked the result.")]
        rows += [{"stage": "stopped", "reason": r} for r in ("Drain stopped: the story spent its ceiling", "Held by the fresh reader", "tests failed", "usage limit")]
        self.assertEqual(4, len(bug_intake.run_candidates(rows)))
        refused = [{"story": f"story-{n}", "stage": "stopped", "reason": "Landing refused: weakened-test", "at": "2999-01-01T00:00:00Z"} for n in (1, 2, 3)]
        self.assertEqual(4, len(bug_intake.run_candidates(rows + refused[:2])))  # two stories are not a pattern
        found = bug_intake.run_candidates(rows + refused)
        self.assertEqual(5, len(found))
        self.assertIn("- story-3: Landing refused: weakened-test", found[-1]["text"])

    def test_a_hook_crash_row_is_a_candidate_and_candidates_that_differ_in_hex_numbers_or_worktree_paths_share_a_signature(self):
        failure_log.record("hook-crash", "guard: ValueError()", "r")
        self.assertEqual(1, len(bug_intake.hook_candidates()))
        self.assertEqual(intake.signature("drain", "crash 12 at /x/_worktrees/oc-1/f.py in deadbeef01"),
                         intake.signature("drain", "crash 345 at /y/_worktrees.noindex/oc-9/f.py in cafebabe99"))

    def test_a_bug_is_filed_once_and_its_signature_is_never_read_again(self):
        self.prime()  # makes bug-seen.json, so older rows are not read
        self.assertEqual(1, self.run_bugs("BUG\n" + BODY))
        self.assertIn("The open stories", self.prompts[0][0])
        self.assertEqual(0, self.run_bugs("BUG\n" + BODY))
        self.assertEqual(1, len(self.prompts))

    def test_with_no_error_epic_only_a_bug_says_which_key_and_file_and_it_files_once_the_key_is_there(self):  # #1511
        os.chdir(self.home)  # a root with no config file, wherever the tests run from
        bare, said = {"repoOwner": "o", "repoName": "r"}, []
        self.run_bugs("", cfg=bare, say=said.append)
        self.stop("Close refused: a feature")
        self.run_bugs("NOT A BUG\nIt is a feature.", cfg=bare, say=said.append)
        self.assertEqual([], said)
        self.stop("Close refused: no commit")
        for _ in range(2):  # the held bug is said again and never read again
            said.clear()
            self.assertEqual(0, self.run_bugs("BUG\n" + BODY, cfg=bare, say=said.append))
            self.assertEqual(1, len(said))
            self.assertIn(f"add the errorEpic key, set to an epic's issue number, to {Path('docs/backlog-config.local.json')}", said[0])
        self.assertEqual(2, len(self.prompts))
        said.clear()
        self.assertEqual(1, self.run_bugs("", say=said.append))
        self.assertEqual([], said)
        self.assertIn("Epic: #5\n", self.bodies[0])

    def test_a_held_bug_whose_repo_is_gone_is_skipped_and_the_others_still_file(self):  # #1511
        root = temp_dir(self)
        held = {"verdict": "bug", "title": "t", "body": BODY}
        seen = {"gone": {**held, "repo": str(root / "gone")}, "here": {**held, "repo": str(root)}}
        bug_intake.seen_path().write_text(json.dumps({"created": failure_log.stamp(), "seen": seen}))
        self.assertEqual(1, self.run_bugs("", root=root))
        saved = json.loads(bug_intake.seen_path().read_text())["seen"]
        self.assertEqual(77, saved["here"]["story"])
        self.assertNotIn("story", saved["gone"])

    def test_a_record_over_90_days_old_expires_unless_it_holds_a_story_or_a_body(self):
        old = "2000-01-01T00:00:00Z"
        seen = {"covered": {"verdict": "covered #9", "at": old}, "not-a-bug": {"verdict": "not a bug", "at": old},
                "story": {"verdict": "bug", "at": old, "story": 4}, "body": {"verdict": "bug", "at": old, "title": "t", "body": BODY, "repo": str(self.home / "gone")},
                "new": {"verdict": "covered #9", "at": failure_log.stamp()}}
        bug_intake.seen_path().write_text(json.dumps({"created": failure_log.stamp(), "seen": seen}))
        self.run_bugs("")
        self.assertEqual({"story", "body", "new"}, set(json.loads(bug_intake.seen_path().read_text())["seen"]))

    def test_a_bug_is_held_and_the_owner_is_told_the_key_when_its_errorEpic_is_deleted(self):  # #1567, #1694
        self.prime()
        for reply, told in ((mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)"), True),
                            (mock.Mock(returncode=1, stdout="", stderr="gh: This issue was deleted (HTTP 410)"), True),
                            (mock.Mock(returncode=1, stdout="", stderr="gh: Server Error (HTTP 500)"), False)):  # unreadable: held silently
            with self.subTest(stderr=reply.stderr):
                said = []
                self.assertEqual(0, self.run_bugs("BUG\n" + BODY, gh=self.epic_gh(reply), say=said.append))
                self.assertEqual([], self.bodies)  # the story is never filed under the epic
                self.assertEqual(told, len(said) == 1)
                if told:
                    self.assertIn("errorEpic #5 is deleted", said[0])
                    self.assertIn("docs/backlog-config", said[0])
                else:
                    self.assertEqual([], said)

    def test_a_bug_is_filed_under_a_closed_errorEpic_and_the_epic_is_not_reopened(self):  # #1694
        self.prime()
        closed = mock.Mock(returncode=0, stdout=json.dumps({"number": 5, "state": "closed"}), stderr="")
        said, reads = [], []
        def gh(args):
            if args[0] == "repos/o/r/issues/5":
                reads.append(args)
                return closed
            return self.gh(args)
        self.assertEqual(1, self.run_bugs("BUG\n" + BODY, gh=gh, say=said.append))
        self.assertEqual([], said)  # no errorEpic line is printed
        self.assertIn("Epic: #5\n", self.bodies[0])
        self.assertFalse(any(x == "repos/o/r/issues/5" for a in self.calls for x in a))  # the epic is never written to
        self.assertTrue(reads)

    def test_a_bug_held_before_its_errorEpic_closed_is_filed_on_the_next_run(self):  # #1694
        root = temp_dir(self)
        held = {"verdict": "bug", "title": "t", "body": BODY + "\n\nEpic: #0\n", "repo": str(root)}
        bug_intake.seen_path().write_text(json.dumps({"created": failure_log.stamp(), "seen": {"held": held}}))
        closed = mock.Mock(returncode=0, stdout=json.dumps({"number": 5, "state": "closed"}), stderr="")
        self.assertEqual(1, self.run_bugs("", root=root, gh=self.epic_gh(closed)))
        saved = json.loads(bug_intake.seen_path().read_text())["seen"]
        self.assertEqual(77, saved["held"]["story"])
        self.assertIn("\n\nEpic: #5\n", self.bodies[0])  # the filed text, since the record keeps no body
        self.assertNotIn("body", saved["held"])

    def test_a_verdict_is_recorded_and_read_once_and_a_reply_with_none_is_read_again(self):  # #1483
        self.run_bugs("")  # makes bug-seen.json, so the failures below are new
        for reply, recorded in (("NOT A BUG\nIt is a feature.", "not a bug"), ("I could not tell from the files I read.", None)):
            with self.subTest(reply=reply):
                reason = f"Close refused: {reply[:3]}"
                self.stop(reason)
                for read in (1, 0 if recorded else 1):
                    before = len(self.prompts)
                    self.assertEqual(0, self.run_bugs(reply))
                    self.assertEqual(read, len(self.prompts) - before)
                seen = json.loads((self.home / "bug-seen.json").read_text())["seen"].get(intake.signature("drain", reason), {})
                self.assertEqual(recorded, seen.get("verdict"))
                self.assertEqual([], self.bodies)

    def test_each_answer_is_read_on_the_first_line_or_after_one_line_of_note(self):  # #1477
        for text, answer in (("BUG\nx", "bug"), ("Checked.\n**REGRESSION**\nx", "regression"), ("Checked.\nCOVERED #12\nx", "covered #12"),
                             ("I've opened the files and I'm about to answer.\n\nBUG\nx", "bug"),
                             ("COVERED by #12: it does.", "covered #12"), ("NOT A BUG. A feature.", "not a bug"), ("Checked.\nNOT A BUG\nx", "not a bug"),
                             ("BUG—the close fails", "bug"), ("**REGRESSION**—it broke", "regression"), ("COVERED—#12", "covered #12")):
            with self.subTest(text=text):
                self.assertEqual(answer, bug_intake.parse(text)[0])

    def test_a_covered_failure_comments_on_the_open_story(self):
        self.prime()
        self.run_bugs("COVERED #12\nOpen story 12 covers it.", opened=[{"number": 12, "title": "t"}])
        self.assertIn(["-X", "POST", "repos/o/r/issues/12/comments"], [c[:3] for c in self.calls])
        self.stop("Close refused: other")
        self.calls.clear()
        self.run_bugs("COVERED #13\nStory 13 is closed.", opened=[{"number": 12, "title": "t"}])
        self.assertNotIn("repos/o/r/issues/13/comments", [c[2] for c in self.calls if "POST" in c])  # a closed story is neither commented on nor recorded
        self.assertNotIn(intake.signature("drain", "Close refused: other"), json.loads((self.home / "bug-seen.json").read_text())["seen"])  # #1888
        prompts = len(self.prompts)
        self.run_bugs("COVERED #13\nStory 13 is closed.", opened=[{"number": 12, "title": "t"}])  # the second run reads it again
        self.assertEqual(prompts + 1, len(self.prompts))

    def test_rows_older_than_bug_seen_json_are_never_read_and_a_run_reads_three(self):
        self.stop("Close refused: old", at="2000-01-01T00:00:00Z")
        self.run_bugs("NOT A BUG\nx")
        self.assertEqual([], self.prompts)
        for i in "abcde":
            self.stop(f"Close refused: reason {i}x")
        self.run_bugs("NOT A BUG\nx")
        self.assertEqual(3, len(self.prompts))

    def test_a_fourth_bug_waits_for_the_next_day_and_the_owner_queue_gets_nothing(self):
        self.run_bugs("")
        for i in "abcd":
            self.stop(f"Close refused: reason {i}x")
        now = intake.datetime.datetime(2999, 1, 1, tzinfo=intake.datetime.timezone.utc)
        _intake_patches(self, [])
        with mock.patch.object(bug_intake, "file_story", return_value=77) as filed:
            read = lambda *a, **k: {"verdict": "findings", "text": "BUG\n" + BODY}
            self.assertEqual(3, bug_intake.bugs(Path("."), gh=self.gh, read=read, now=now, say=print))
            self.assertEqual(1, bug_intake.bugs(Path("."), gh=self.gh, read=read, now=now.replace(day=2), say=print))
        self.assertEqual(4, filed.call_count)
        self.assertEqual([], owner_queue.open_items())

    def test_a_bug_story_that_fails_the_format_check_keeps_the_verdict_and_queues_one_line(self):  # #1813
        self.prime()
        bad = "BUG\n" + BODY.replace("    Then c\n", "")
        self.assertEqual(0, self.run_bugs(bad))
        self.assertEqual(0, self.run_bugs(bad))  # a later run does not read it again
        entry = json.loads((self.home / "bug-seen.json").read_text())["seen"][intake.signature("drain", "Close refused: no commit")]
        line, = [i["step"] for i in owner_queue.open_items()]
        self.assertEqual(("bug", 1, [], 'the story fails the format check (Scenario "y" lacks Then)'), (entry["verdict"], len(self.prompts), self.bodies, entry["not_filed"]))
        self.assertIn("Close refused: no commit", line)
        self.assertIn('the story fails the format check (Scenario "y" lacks Then)', line)
        self.assertIn("Root cause: scripts/lib/a.py:1", line)

    def test_a_whole_suite_step_is_asked_for_the_covering_tests_once_and_refused_when_it_stays(self):
        self.prime()
        flagged = "BUG\n" + BODY.replace("Then c", "Then the full test suite passes")
        fixed = "BUG\n" + BODY.replace("Then c", "Then `python3 scripts/lib/smoke_runner.py . test_intake.py` passes")
        for replies, filed in (([flagged, fixed], 1), ([flagged, flagged], 0)):
            with self.subTest(filed=filed):
                bug_intake.seen_path().unlink(missing_ok=True)
                owner_queue.path().unlink(missing_ok=True)
                self.prompts.clear(), self.bodies.clear()
                self.run_bugs(replies)
                self.assertEqual(2, len(self.prompts))  # the reader is asked once, and only once
                self.assertIn("smoke_runner.py . FILE", self.prompts[1][0])
                if filed:
                    self.assertIn("Then `python3 scripts/lib/smoke_runner.py . test_intake.py` passes", self.bodies[0])
                else:
                    self.assertEqual([], self.bodies)
                    line, = [i["step"] for i in owner_queue.open_items()]
                    self.assertIn('Whole-suite run in "Then the full test suite passes"', line)

    def test_a_red_ci_run_carries_the_end_of_the_failing_job_log(self):  # #1483
        log = "\n".join([*(f"line {i}" for i in range(1, 100)), f"line 100 {Path.home()}/work/a.py mail builder@example.com"]) + "\n"
        replies = {"runs?": {"workflow_runs": [{"id": 9, "conclusion": "failure", "created_at": "2999-01-01T00:00:00Z", "html_url": "u"}]},
                   "jobs": {"jobs": [{"id": 4, "name": "test", "conclusion": "failure", "steps": [{"name": "Run tests", "conclusion": "failure"}]}]}}

        def gh(args):
            path = args[0]
            if path.endswith("/logs"):
                return mock.Mock(returncode=0, stdout=log)
            return mock.Mock(returncode=0, stdout=json.dumps(replies["runs?" if "runs?" in path else "jobs"]))
        cand = bug_intake.ci_candidate("o/r", gh, "staging")
        self.assertIn("line 100", cand["text"])
        self.assertIn(f"line {100 - bug_intake.LOG_LINES + 1}\n", cand["text"])
        self.assertNotIn("line 1\n", cand["text"])
        self.assertEqual("staging", cand["branch"])
        self.assertNotIn(str(Path.home()), cand["text"])  # #1866: a home path and an address never reach the public story
        self.assertNotIn("builder@example.com", cand["text"])
        self.assertIn("~/work/a.py mail (email left out)", cand["text"])

    def test_a_failed_run_keeps_the_stories_it_filed(self):  # #1866
        def held(title):
            return {"verdict": "bug", "at": "2999-01-01T00:00:00Z", "title": title, "body": f"{title}\n\nEpic: #0\n"}
        sig = [intake.signature("drain", f"Close refused: {n}") for n in ("one", "two")]
        bug_intake.seen_path().write_text(json.dumps({"created": failure_log.stamp(), "seen": {sig[0]: held("First"), sig[1]: held("Second")}}))
        posted = []

        def gh(args):
            if "POST" in args:
                if posted:
                    raise subprocess.TimeoutExpired(args, 60)  # the second filing times out
                posted.append(args)
                return mock.Mock(returncode=0, stdout=json.dumps({"number": 51}), stderr="")
            return self.gh(args)
        _intake_patches(self, [])
        with mock.patch.object(batch_project, "with_queue"), self.assertRaises(subprocess.TimeoutExpired):
            bug_intake.bugs(Path("."), gh=gh, read=lambda *a, **k: {"verdict": "none", "text": ""}, say=lambda *_: None)
        saved = json.loads(bug_intake.seen_path().read_text())["seen"]
        self.assertEqual(51, saved[sig[0]]["story"])
        self.assertNotIn("story", saved[sig[1]])

    def test_an_outside_issue_title_is_left_out_of_the_readers_question(self):  # #1630
        self.prime()
        opened = [{"number": n, "title": f"title of {who}", "author_association": who} for n, who in enumerate(("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "NONE"), 20)]
        self.run_bugs("NOT A BUG\nx", opened=opened)
        task = self.prompts[0][0]
        for who in ("OWNER", "MEMBER", "COLLABORATOR"):
            self.assertIn(f"title of {who}", task)
        for who in ("CONTRIBUTOR", "NONE"):
            self.assertNotIn(f"title of {who}", task)

    def test_a_recurrence_reopens_a_story_closed_before_it_and_leaves_an_open_one_or_a_later_close(self):  # #1630, #1867, #1888, #2464
        far, near = "2999-01-01T00:00:00Z", "2998-01-01T00:00:00Z"  # the failure's time, and the time kept on the entry
        refused = mock.Mock(returncode=1, stdout="", stderr="")
        # story, its entry's own fields, the open issues read, when it closed, whether GitHub refuses the reopen, and whether the failure tries to reopen it
        for story, own, opened, closed, refuse, tries in (
                (30, {}, [{"number": 30, "title": "t", "author_association": "NONE"}], "", False, False),  # open counts as open whoever wrote it
                (31, {"repo": str(intake.OC_ROOT)}, [], "2998-06-01T00:00:00Z", False, True),  # filed in OliverCode's origin, so it reopens there
                (32, {}, [], "2999-06-01T00:00:00Z", False, False),  # a failure from before the close is the one the story fixed
                (33, {}, [], "2998-06-01T00:00:00Z", False, True),
                (34, {}, [], "2998-06-01T00:00:00Z", True, True)):  # a refused reopen posts no comment and keeps the entry's at, so the next run tries again
            with self.subTest(story=story), mock.patch.object(intake.agent_loop, "origin_of", return_value="me/oc"), mock.patch.object(board_api.gitfiles, "origin_of", return_value="me/oc"):
                mine, reason, sent = "me/oc" if own else "o/r", f"Close refused: {story}", []

                def gh(args):
                    if args == [f"repos/{mine}/issues/{story}"]:
                        return mock.Mock(returncode=0, stdout=json.dumps({"state": "closed", "closed_at": closed}), stderr="")
                    if "PATCH" in args:
                        sent.append(args)
                    return refused if "PATCH" in args and refuse else self.gh(args)
                (self.home / "run-log.jsonl").unlink(missing_ok=True)
                self.stop(reason)
                key = intake.signature("drain", reason)
                bug_intake.seen_path().write_text(json.dumps({"created": failure_log.stamp(), "seen": {key: {"verdict": "bug", "story": story, "at": near, **own}}}))
                self.calls.clear()
                self.run_bugs("", opened=opened, gh=gh)
                reopened = tries and not refuse
                self.assertEqual([["-X", "PATCH", f"repos/{mine}/issues/{story}", "-f", "state=open"]] * tries, sent)
                self.assertEqual([f"repos/{mine}/issues/{story}/comments"] * reopened, [c[2] for c in self.calls if "POST" in c])
                self.assertEqual(far if reopened else near, json.loads(bug_intake.seen_path().read_text())["seen"][key]["at"])

    def test_a_pull_request_run_is_skipped_and_the_older_runs_are_judged(self):  # #1630
        def failed(rows, runs):
            listed = [{"id": n, "event": event, "conclusion": result} for n, (event, result) in enumerate(rows)]
            gh = lambda args: mock.Mock(returncode=0, stdout=json.dumps({"workflow_runs": listed}))
            return intake.failed_ci_run("o/r", gh, runs=runs).get("id")
        for event in ("pull_request", "pull_request_target"):
            with self.subTest(event=event):
                self.assertIsNone(failed([(event, "failure"), ("push", "success")], 1))  # bug intake
                self.assertEqual(1, failed([(event, "success"), ("push", "failure")], 1))
                self.assertIsNone(failed([(event, "failure"), ("push", "failure"), ("push", "success")], 2))  # the drain
                self.assertEqual(1, failed([(event, "failure"), ("push", "failure"), ("push", "failure")], 2))
                self.assertIsNone(failed([(event, "failure")], 1))

    def test_the_story_writer_adds_the_fit_line_and_the_second_opinion_result(self):  # #1437
        for reply in (BODY, BODY.replace("Fit: reuses scripts/lib/a.py.\n\n", "")):
            body = bug_intake.story_text(reply, {"branch": "", "sig": "s", "text": "t"}, 5, "Repairs: #3001")[1]
            self.assertEqual([], check_body(body, files=True, fit=True))
            self.assertEqual(1, body.count("Fit:"))
        for form in ("**Blocked by:** #12", "- Blocked by: #12", "Blocked by: none."):  # #2148: the drain's pattern reads the same lines
            with self.subTest(form=form):
                self.assertEqual([], check_body(re.sub(r"^.*Blocked by:.*$", form, body, flags=re.M), files=True, fit=True))
        self.assertIn("Priority: P0.", bug_intake.story_text(BODY, {"branch": "staging", "sig": "s", "text": "t"}, 5, "Repairs: #3001")[1])  # a staging CI story is P0
        self.assertIn("Priority: P2.", bug_intake.story_text(BODY, {"branch": "", "sig": "s", "text": "t"}, 5, "Repairs: #3001")[1])

    def test_the_repairs_line_names_the_story_of_the_newest_commit_that_changed_the_root_cause(self):  # #3028
        rest = "Root cause: scripts/lib/bug_intake.py::bugs\nFit: none."
        with mock.patch.object(bug_intake.gitfiles, "out", return_value="Fix the reader (#3001)\n"):
            self.assertEqual("Repairs: #3001", bug_intake.repaired_by(Path("/r"), rest))
            self.assertIn("Repairs: #3001", bug_intake.story_text(rest, {"branch": "", "sig": "s", "text": "t"}, 5,
                                                                  bug_intake.repaired_by(Path("/r"), rest))[1])
        with mock.patch.object(bug_intake.gitfiles, "out", return_value="Add the reader\n"):
            self.assertTrue(bug_intake.repaired_by(Path("/r"), rest).startswith("Repairs: none found, because"))
        self.assertTrue(bug_intake.repaired_by(Path("/r"), "Fit: none.").startswith("Repairs: none found, because"))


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
        (self.home / "gh-writes.json").write_text(json.dumps([int(time.time()) - 120] * 150))  # the drain's share is spent, and the write is still sent
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_LANE": "drain"}):
            board_api.gh_api(["repos/o/r/issues/7/comments", "-f", "body=x"])
        self.assertEqual((1, [int] * 151), (self.sent.call_count, [type(t) for t in recorded_writes(self.home)]))


class TestCountedValidations(unittest.TestCase):
    """Which drain validations the run log counts."""

    @staticmethod
    def drain(n, seconds, repo="r", **extra):
        """A drain build's validating row and its landing row, whose seconds are the validation's."""
        return [{"story": f"story-{n}", "repo": repo, "stage": "validating", **extra}, {"story": f"story-{n}", "repo": repo, "stage": "landing", "seconds": seconds, **extra}]

    def test_the_validation_is_the_landing_rows_seconds_and_a_reader_or_another_landing_between_leaves_it_out(self):  # which times count, #1691
        reader = lambda n, slug="o/r": {"story": f"story-{n}-review", "slug": slug, "round": 1}
        first, last = self.drain(1, 400)
        for name, rows, want in (
                ("the landing's seconds", self.drain(1, 400), [400]),
                ("a reader between", [first, reader(1), last], []),
                ("a reader of another repo is not this one's", [first, reader(1, "o/other"), last], [400]),
                ("story 2 landed between story 1's rows", [first, *self.drain(2, 401), last], [401]),
                ("a chat build is not measured", self.drain(3, 900, runner="thread"), []),
                ("another repo's rows", self.drain(1, 400, repo="other"), [])):
            with self.subTest(name):
                self.assertEqual(want, slowdowns.counted_validations(rows, "r", "o/r"))
        rows = [{**r, "at": "2026-11-29T10:00:00Z"} for r in self.drain(1, 400)]
        self.assertEqual([(400, "2026-11-29T10:00:00Z", "story-1")], slowdowns.counted_validations(rows, "r", "o/r", timed=True))


class TestOwnRepoOnly(unittest.TestCase):
    """Bug intake sends an issue or a comment only to the repo its checkout comes from and the account can push to (#1744)."""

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

    def bugs(self, may=access):
        """(stories filed, stderr, the issues and comments sent) of one bug intake run, whose read of the account's access MAY answers."""
        def gh(args):
            self.calls.append(args)
            if reply := may(args):
                return reply
            return mock.Mock(returncode=0, stdout=json.dumps({"number": 77, "state": "open"}), stderr="")

        read = mock.Mock()
        with mock.patch.object(intake.open_issues, "fetch", return_value=[]), mock.patch.object(bug_intake, "ci_candidate", return_value=None), \
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err, mock.patch("batch_project.with_queue"):
            filed = bug_intake.bugs(self.root, gh=gh, read=read, say=lambda *_: None)
        read.assert_not_called()
        return filed, err.getvalue(), [c for c in self.calls if "POST" in c or "PATCH" in c]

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
                filed, err, sent = self.bugs(may)
                self.assertEqual((0, [], 1, read), (filed, sent, len(err.splitlines()), self.calls), err)
                for part in said:
                    self.assertIn(part, err)
                self.assertFalse(bug_intake.seen_path().exists())  # nothing is recorded as read

    def test_the_users_own_repo_files_after_one_read_of_its_access(self):
        self.origin("ssh://github.com/O/R.git")
        held = {"verdict": "bug", "title": "t", "body": BODY, "repo": str(self.root)}
        bug_intake.seen_path().write_text(json.dumps({"created": failure_log.stamp(), "seen": {"held": held}}))
        filed, err, sent = self.bugs()
        self.assertEqual((1, "", 1), (filed, err, len(sent)))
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
