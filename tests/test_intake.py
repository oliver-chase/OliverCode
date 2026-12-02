"""Size and Priority, the filing fit check, the repeated-blocker report and bug intake. Only bug intake files a story (#1275)."""

import io
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `-m unittest tests.test_intake` finds _support
from _support import REPO_ROOT, access, git, git_env, recorded_writes, scratch_repo, temp_dir  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import backlog_setup, cmd_owner, intake  # noqa: E402
from test_status import scheduled_runs  # noqa: E402


class TestSizeAndPriority(unittest.TestCase):
    def test_the_stated_lines_win_and_the_body_length_sizes_the_rest(self):
        self.assertEqual("S", intake.size_of({"body": "Priority: P1. Size: S. Work type: Story."}))
        self.assertEqual("P1", intake.priority_of({"body": "Priority: P1. Size: S."}))
        self.assertEqual("XS", intake.size_of({"body": "short"}))
        self.assertEqual("XL", intake.size_of({"body": "x" * 5000}))
        self.assertEqual("P0", intake.priority_of({"title": "A leaked secret", "body": ""}))
        self.assertEqual("P1", intake.priority_of({"title": "The run is broken", "body": ""}))
        self.assertEqual("P2", intake.priority_of({"title": "Add a flag", "body": ""}))
        self.assertEqual("P2", intake.priority_of({"title": "security", "body": "Given a security leak\n\nPriority: P2. Size: S."}))  # #1867: the line wins over the word
        self.assertEqual("P3", intake.priority_of({"title": "security", "body": "Given a security leak\n\nPriority: P3. Size: S."}))  # #1867: the lowest line, with the word
        self.assertEqual("P1", intake.priority_of({"title": "x", "body": "**Priority:** P1. Size: S."}))  # #1867: bold-marked line


def _own_origin(case):
    """Every checkout's origin reads as o/r, OliverCode's own as its real one, so a test of what bug intake files is not refused (#1744)."""
    real = backlog_setup.origin_owner_name
    case.enterContext(mock.patch.object(backlog_setup, "origin_owner_name", lambda where: real(where) if Path(where) == intake.OC_ROOT else ("o", "r")))


def _commit(repo, files, message):
    for rel in files:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)


def _origin_and_clone(case, files, branch="main"):
    """A bare origin whose `branch` holds `files`, a seed that pushes to it, and a clone made from it: (origin, seed, clone)."""
    base = temp_dir(case, resolve=True)
    origin = scratch_repo(base / "origin.git", bare=True, branch=branch)
    seed = scratch_repo(base / "seed", branch=branch)
    _commit(seed, files, "seed")
    git(seed, "push", "-q", str(origin), branch)
    git(base, "clone", "-q", str(origin), str(base / "clone"))
    return origin, seed, base / "clone"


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

    def test_a_path_not_on_origin_main_and_not_created_is_printed_with_the_ref_read(self):
        _, _, clone = _origin_and_clone(self, ["a.py"])
        _, lines = intake.fit("Files area: a.py, b.py, c.py, word\nCreates: c.py\n", "New", {}, clone)
        self.assertEqual(["New: Files area names b.py, which is not on origin/main and no Creates line names it"], lines)

    def test_a_check_with_no_copy_of_the_branch_says_it_did_not_run(self):
        empty = scratch_repo(temp_dir(self, resolve=True) / "empty", branch="main")
        _, lines = intake.fit("Files area: a.py\n", "New", {}, empty)
        self.assertEqual(["New: the Files area check did not run, because the checkout holds no copy of main on origin or locally"], lines)

    def test_a_dot_file_and_a_dot_folder_keep_their_leading_dot(self):  # #1680
        self.assertEqual([".env.example", ".github/workflows/ci.yml"],
                         intake.files_area("Files area: .env.example, .github/workflows/ci.yml\n"))

    def test_punctuation_around_a_dot_path_is_dropped_and_the_dot_stays(self):  # #1680
        self.assertEqual([".env.example", ".github/workflows/ci.yml", ".env"],
                         intake.files_area("Files area: `.env.example`, [.github/workflows/ci.yml], (.env).\n"))

    def test_a_backticked_path_with_spaces_is_one_entry(self):  # #1748
        self.assertEqual(["Operations Vault/01 - Skills/scripts/validate.sh", "README.md"],
                         intake.files_area("Files area: `Operations Vault/01 - Skills/scripts/validate.sh`, README.md\n"))

    def test_the_land_gate_counts_a_spaced_file_as_inside_the_area(self):  # #1748
        area = intake.files_area("Files area: `Operations Vault/01 - Skills/scripts/validate.sh`\n")
        self.assertTrue(intake.in_area("Operations Vault/01 - Skills/scripts/validate.sh", area))
        self.assertFalse(intake.in_area("Operations Vault/other.sh", area))

    def test_a_line_without_backticks_reads_as_before(self):  # #1748
        self.assertEqual(["a.py", "b/c.py", "d.md"], intake.files_area("Files area: a.py, b/c.py; d.md\n"))

    def test_the_size_check_counts_a_backticked_spaced_path_once(self):  # #1748
        import check_story_format as csf
        body = "Files area: `Operations Vault/01 - Skills/a.py`, `Operations Vault/01 - Skills/b.py`\n"
        self.assertEqual({"Operations Vault/01 - Skills/a.py", "Operations Vault/01 - Skills/b.py"}, csf.paths_of(body))

    def test_a_dot_file_on_origin_main_is_not_printed_as_missing(self):  # #1680
        _, _, clone = _origin_and_clone(self, [".env.example"])
        _, lines = intake.fit("Files area: .env.example\n", "New", {}, clone)
        self.assertEqual([], lines)

    def test_a_dot_file_not_on_origin_main_is_printed_with_its_dot(self):  # #1680
        _, _, clone = _origin_and_clone(self, ["env.example"])
        _, lines = intake.fit("Files area: .env.example\n", "New", {}, clone)
        self.assertEqual(1, len(lines))
        self.assertIn("names .env.example", lines[0])

    def test_local_main_behind_origin_reads_origin_main(self):  # #1687
        origin, seed, clone = _origin_and_clone(self, ["a.py"])
        _commit(seed, ["scripts/lib/cmd_headsdown.py"], "new")
        git(seed, "push", "-q", str(origin), "main")
        git(clone, "fetch", "-q", "origin")  # origin/main is fresh, the local main is still behind
        self.assertNotEqual(0, git(clone, "cat-file", "-e", "main:scripts/lib/cmd_headsdown.py", check=False).returncode)  # local main is behind
        _, lines = intake.fit("Files area: scripts/lib/cmd_headsdown.py\n", "New", {}, clone)
        self.assertEqual([], lines)

    def test_an_old_origin_copy_is_fetched_once_before_it_is_read(self):  # #1687
        origin, seed, clone = _origin_and_clone(self, ["a.py"])
        _commit(seed, ["new.py"], "new")
        git(seed, "push", "-q", str(origin), "main")  # origin gained new.py; the clone's origin/main has not fetched it
        self.assertNotEqual(0, git(clone, "cat-file", "-e", "origin/main:new.py", check=False).returncode)  # the clone has not fetched it
        _, lines = intake.fit("Files area: new.py\n", "New", {}, clone)
        self.assertEqual([], lines)

    def test_a_failed_fetch_reads_the_last_copy_and_says_it_may_be_old(self):  # #1687
        origin, _, clone = _origin_and_clone(self, ["a.py", "c.py"])
        git(clone, "remote", "set-url", "origin", str(origin.parent / "gone.git"))
        _, lines = intake.fit("Files area: c.py\n", "New", {}, clone)
        self.assertEqual(["New: the fetch of main failed, so origin/main may be old"], lines)

    def test_no_origin_copy_reads_the_local_branch_of_that_name(self):  # #1687
        repo = scratch_repo(temp_dir(self, resolve=True) / "local", branch="main")
        _commit(repo, ["a.py"], "local")
        _, lines = intake.fit("Files area: a.py, b.py\n", "New", {}, repo)
        self.assertEqual(["New: Files area names b.py, which is not on main and no Creates line names it"], lines)

    def test_an_engine_branch_reads_origins_copy_of_that_branch(self):  # #1687
        origin, seed, clone = _origin_and_clone(self, ["a.py"])
        git(seed, "checkout", "-qb", "staging")
        _commit(seed, ["scripts/lib/cmd_headsdown.py"], "staging")
        git(seed, "push", "-q", str(origin), "staging")
        engine = lambda key, *a, **k: "staging" if key == "engineBranch" else None
        with mock.patch.object(intake.agent_loop, "setting", engine), mock.patch.object(intake.agent_loop, "is_engine_repo", return_value=True):
            _, lines = intake.fit("Files area: scripts/lib/cmd_headsdown.py, nope.py\n", "New", {}, clone)
        self.assertEqual(["New: Files area names nope.py, which is not on origin/staging and no Creates line names it"], lines)


class TestRepeatedBlockers(unittest.TestCase):
    """A blocker the failure log holds three times is reported, two are not, and nothing is filed, commented or remembered (#1275)."""

    def setUp(self):
        home = temp_dir(self)
        p = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home), "OLIVERCODE_FAILURE_LOG": str(home / "failures.log")})
        p.start()
        self.addCleanup(p.stop)
        self.home = home

    def test_three_entries_are_reported_and_two_are_not(self):
        from lib import failure_log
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

    def test_a_refusal_from_a_guard_the_tree_no_longer_has_is_not_reported(self):
        self.assertEqual([], intake.repeated_blockers({("gone_guard", "x"): ["t1", "t2", "t3"]}))


BODY = ("Title: Fix the crash\n**As the owner**, I want the crash fixed, so that drain goes on.\n\n```gherkin\nFeature: x\n  Scenario: y\n    Given a\n    When b\n    Then c\n```\n\n"
        "Root cause: scripts/lib/a.py:1\n\nExisting coverage checked: grep.\n\nFit: reuses.\n\nSize: S. Work type: Story.\n\nFiles area: scripts/lib/a.py\n")


class TestBugIntake(unittest.TestCase):
    def setUp(self):
        from lib import failure_log
        self.log = failure_log
        home = temp_dir(self)
        self.settings = home / "local.json"
        self.settings.write_text('{"engineBranch": "staging"}')  # a maintainer's install; a test of a user's rewrites it
        p = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home), "OLIVERCODE_FAILURE_LOG": str(home / "failures.log"),
                                         "OLIVERCODE_LOCAL_CONFIG": str(self.settings)})
        p.start()
        self.addCleanup(p.stop)
        _own_origin(self)
        self.home = home
        self.calls = []
        self.prompts = []
        self.bodies = []

    def stop(self, reason, at="2999-01-01T00:00:00Z", stage="stopped", repo=""):
        with open(self.home / "run-log.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"story": "story-9", "repo": repo, "stage": stage, "reason": reason, "at": at}) + "\n")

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
        def read(task, *a, **k):
            self.prompts.append((task, k))
            return {"verdict": "findings", "text": answer}
        with mock.patch.object(intake.open_issues, "fetch", return_value=opened or []), \
                mock.patch.object(intake, "backlog_config", return_value=cfg or {"repoOwner": "o", "repoName": "r", "errorEpic": 5}), \
                mock.patch.object(intake, "file_story", side_effect=lambda slug, root, t, b, gh, **_: self.bodies.append(b) or 77), \
                mock.patch.object(intake, "has_backlog_config", return_value=True), mock.patch.object(intake, "ci_candidate", return_value=None):
            return intake.bugs(root, gh=gh or self.gh, read=read, say=say)

    def test_a_user_install_reads_and_files_nothing_for_an_olivercode_checkout(self):  # #1596
        self.settings.write_text("{}")
        self.stop("Close refused: no commit")
        for root in (intake.OC_ROOT, Path(".")):
            self.assertEqual(0, self.run_bugs("BUG\n" + BODY, root=root))
        self.assertEqual(([], [], []), (self.prompts, self.bodies, self.calls))

    def test_a_user_install_files_its_own_repos_faults_and_none_of_olivercodes(self):  # #1596
        self.settings.write_text("{}")
        app = temp_dir(self)
        self.run_bugs("", root=app)
        self.stop("Drain blocked: the worker crashed with ValueError()", repo=app.name)
        self.stop("Drain blocked: the landing queue crashed with x.", repo=app.name)
        self.log.record("hook-crash", "guard: ValueError()", app.name)
        self.assertEqual(0, self.run_bugs("BUG\n" + BODY, root=app))
        self.assertEqual([], self.prompts)
        self.stop("Close refused: engine", repo=app.name)
        own = BODY.replace("scripts/lib/a.py:1", "scripts/lib/intake.py:1")
        for _ in range(2):  # the reader places it in OliverCode's code: read once, filed nowhere
            self.assertEqual(0, self.run_bugs("BUG\n" + own, root=app))
        self.assertEqual((1, [], []), (len(self.prompts), self.bodies, self.calls))
        self.stop("Close refused: the repo's own script failed", repo=app.name)
        self.assertEqual(1, self.run_bugs("BUG\n" + BODY, root=app))

    def test_a_user_install_holds_a_bug_saved_for_olivercode(self):  # #1596
        self.settings.write_text("{}")
        held = {"verdict": "bug", "title": "t", "body": BODY, "repo": str(intake.OC_ROOT)}
        intake.seen_path().write_text(json.dumps({"created": self.log.stamp(), "seen": {"held": held}}))
        self.assertEqual(0, self.run_bugs("", root=temp_dir(self)))
        self.assertEqual([], self.bodies)

    def test_only_a_crash_a_fatal_stop_or_a_refused_close_is_a_candidate(self):
        rows = [{"stage": "stopped", "reason": r} for r in ("Drain blocked: the worker crashed with ValueError()", "Drain blocked: the landing queue crashed with x.",
                                                            "Close refused: no commit", "Drain blocked: The model finished, but nothing checked the result.")]
        rows += [{"stage": "stopped", "reason": r} for r in ("Drain stopped: the story spent its ceiling", "Held by the fresh reader", "tests failed", "usage limit")]
        self.assertEqual(4, len(intake.run_candidates(rows)))

    def test_candidates_that_differ_in_hex_numbers_or_worktree_paths_share_a_signature(self):
        a = intake.signature("drain", "crash 12 at /x/_worktrees/oc-1/f.py in deadbeef01")
        b = intake.signature("drain", "crash 345 at /y/_worktrees/oc-9/f.py in cafebabe99")
        self.assertEqual(a, b)

    def test_a_hook_crash_is_recorded_when_a_guard_raises(self):
        sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
        import pretool_guard

        def boom():
            raise ValueError("bad")
        self.assertIsNone(pretool_guard._safely(boom))
        self.assertEqual("hook-crash", self.log.entries()[-1][2])
        self.assertIn("ValueError", self.log.entries()[-1][3])
        self.assertEqual(1, len(intake.hook_candidates()))

    def test_a_bug_is_filed_once_and_its_signature_is_never_read_again(self):
        self.run_bugs("")  # makes bug-seen.json, so older rows are not read
        self.stop("Close refused: no commit")
        self.assertEqual(1, self.run_bugs("BUG\n" + BODY))
        self.assertIn("The open stories", self.prompts[0][0])
        self.assertEqual(0, self.run_bugs("BUG\n" + BODY))
        self.assertEqual(1, len(self.prompts))

    def test_with_no_error_epic_only_a_bug_says_which_key_and_file_and_it_files_once_the_key_is_there(self):  # #1511
        self.addCleanup(os.chdir, os.getcwd())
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
        (root / "docs").mkdir()
        (root / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", "errorEpic": 5}))
        held = {"verdict": "bug", "title": "t", "body": BODY}
        seen = {"gone": {**held, "repo": str(root / "gone")}, "here": {**held, "repo": str(root)}}
        intake.seen_path().write_text(json.dumps({"created": self.log.stamp(), "seen": seen}))
        with mock.patch.object(intake.open_issues, "fetch", return_value=[]), mock.patch.object(intake, "ci_candidate", return_value=None), \
                mock.patch.object(intake, "file_story", return_value=77):
            self.assertEqual(1, intake.bugs(root, gh=self.gh, say=lambda *_: None))
        saved = json.loads(intake.seen_path().read_text())["seen"]
        self.assertEqual(77, saved["here"]["story"])
        self.assertNotIn("story", saved["gone"])

    def test_a_bug_is_held_and_the_owner_is_told_the_key_when_its_errorEpic_is_deleted(self):  # #1567, #1694
        self.run_bugs("")
        self.stop("Close refused: no commit")
        for reply in (mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)"),
                      mock.Mock(returncode=1, stdout="", stderr="gh: This issue was deleted (HTTP 410)")):
            said = []
            self.assertEqual(0, self.run_bugs("BUG\n" + BODY, gh=self.epic_gh(reply), say=said.append))
            self.assertEqual([], self.bodies)  # the story is never filed under the epic
            self.assertEqual(1, len(said))
            self.assertIn("errorEpic #5 is deleted", said[0])
            self.assertIn("docs/backlog-config", said[0])
            self.assertIn("errorEpic", said[0])

    def test_a_bug_is_filed_under_a_closed_errorEpic_and_the_epic_is_not_reopened(self):  # #1694
        self.run_bugs("")
        self.stop("Close refused: no commit")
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
        (root / "docs").mkdir()
        (root / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", "errorEpic": 5}))
        held = {"verdict": "bug", "title": "t", "body": BODY + "\n\nEpic: #0\n", "repo": str(root)}
        intake.seen_path().write_text(json.dumps({"created": self.log.stamp(), "seen": {"held": held}}))
        closed = mock.Mock(returncode=0, stdout=json.dumps({"number": 5, "state": "closed"}), stderr="")
        def gh(args):
            return closed if args[0] == "repos/o/r/issues/5" else self.gh(args)
        with mock.patch.object(intake.open_issues, "fetch", return_value=[]), mock.patch.object(intake, "ci_candidate", return_value=None), \
                mock.patch.object(intake, "file_story", return_value=77):
            self.assertEqual(1, intake.bugs(root, gh=gh, say=lambda *_: None))
        saved = json.loads(intake.seen_path().read_text())["seen"]
        self.assertEqual(77, saved["held"]["story"])
        self.assertIn("\n\nEpic: #5\n", saved["held"]["body"])

    def test_a_bug_is_held_silently_when_its_errorEpic_cannot_be_read(self):  # #1567
        self.run_bugs("")
        self.stop("Close refused: no commit")
        said = []
        self.assertEqual(0, self.run_bugs("BUG\n" + BODY, gh=self.epic_gh(mock.Mock(returncode=1, stdout="", stderr="gh: Server Error (HTTP 500)")), say=said.append))
        self.assertEqual([], self.bodies)
        self.assertEqual([], said)

    def test_not_a_bug_is_recorded_and_files_nothing(self):
        self.run_bugs("")
        self.stop("Close refused: no commit")
        self.assertEqual(0, self.run_bugs("NOT A BUG\nIt is a feature."))
        self.assertEqual("not a bug", json.loads((self.home / "bug-seen.json").read_text())["seen"][intake.signature("drain", "Close refused: no commit")]["verdict"])

    def test_a_bug_after_a_progress_note_is_filed(self):  # #1477
        self.run_bugs("")
        self.stop("Close refused: no commit")
        self.assertEqual(1, self.run_bugs("I've opened the files and I'm about to answer.\n\nBUG\n" + BODY))
        self.assertEqual("bug", json.loads((self.home / "bug-seen.json").read_text())["seen"][intake.signature("drain", "Close refused: no commit")]["verdict"])

    def test_each_answer_is_read_on_the_first_line_or_after_one_line_of_note(self):  # #1477
        for text, answer in (("BUG\nx", "bug"), ("Checked.\n**REGRESSION**\nx", "regression"), ("Checked.\nCOVERED #12\nx", "covered #12"),
                             ("COVERED by #12: it does.", "covered #12"), ("NOT A BUG. A feature.", "not a bug"), ("Checked.\nNOT A BUG\nx", "not a bug"),
                             ("BUG—the close fails", "bug"), ("**REGRESSION**—it broke", "regression"), ("COVERED—#12", "covered #12")):
            with self.subTest(text=text):
                self.assertEqual(answer, intake.parse(text)[0])

    def test_a_covered_failure_comments_on_the_open_story(self):
        self.run_bugs("")
        self.stop("Close refused: no commit")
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
        with mock.patch.object(intake.open_issues, "fetch", return_value=[]), mock.patch.object(intake, "ci_candidate", return_value=None), mock.patch.object(intake, "has_backlog_config", return_value=True), \
                mock.patch.object(intake, "backlog_config", return_value={"repoOwner": "o", "repoName": "r", "errorEpic": 5}), \
                mock.patch.object(intake, "file_story", return_value=77) as filed:
            read = lambda *a, **k: {"verdict": "findings", "text": "BUG\n" + BODY}
            self.assertEqual(3, intake.bugs(Path("."), gh=self.gh, read=read, now=now, say=print))
            self.assertEqual(1, intake.bugs(Path("."), gh=self.gh, read=read, now=now.replace(day=2), say=print))
        self.assertEqual(4, filed.call_count)

    def test_a_bug_story_that_fails_the_format_check_keeps_the_verdict_and_queues_one_line(self):  # #1813
        self.run_bugs("")
        self.stop("Close refused: no commit")
        bad = "BUG\n" + BODY.replace("    Then c\n", "")
        self.assertEqual(0, self.run_bugs(bad))
        self.assertEqual(0, self.run_bugs(bad))  # a later run does not read it again
        entry = json.loads((self.home / "bug-seen.json").read_text())["seen"][intake.signature("drain", "Close refused: no commit")]
        line, = [i["step"] for i in cmd_owner.open_items()]
        self.assertEqual(("bug", 1, [], 'the story fails the format check (Scenario "y" lacks Then)'), (entry["verdict"], len(self.prompts), self.bodies, entry["not_filed"]))
        self.assertIn("Close refused: no commit", line)
        self.assertIn('the story fails the format check (Scenario "y" lacks Then)', line)
        self.assertIn("Root cause: scripts/lib/a.py:1", line)

    def test_an_unjudged_reply_is_not_recorded_and_the_next_run_reads_it_again(self):  # #1483
        self.run_bugs("")
        self.stop("Close refused: no commit")
        self.assertEqual(0, self.run_bugs("I could not tell from the files I read."))
        self.assertNotIn(intake.signature("drain", "Close refused: no commit"), json.loads((self.home / "bug-seen.json").read_text())["seen"])
        self.run_bugs("NOT A BUG\nIt is a feature.")
        self.assertEqual(2, len(self.prompts))

    def test_a_red_ci_run_carries_the_end_of_the_failing_job_log(self):  # #1483
        log = "\n".join([*(f"line {i}" for i in range(1, 100)), f"line 100 {Path.home()}/work/a.py mail builder@example.com"]) + "\n"
        replies = {"runs?": {"workflow_runs": [{"id": 9, "conclusion": "failure", "created_at": "2999-01-01T00:00:00Z", "html_url": "u"}]},
                   "jobs": {"jobs": [{"id": 4, "name": "test", "conclusion": "failure", "steps": [{"name": "Run tests", "conclusion": "failure"}]}]}}

        def gh(args):
            path = args[0]
            if path.endswith("/logs"):
                return mock.Mock(returncode=0, stdout=log)
            return mock.Mock(returncode=0, stdout=json.dumps(replies["runs?" if "runs?" in path else "jobs"]))
        cand = intake.ci_candidate("o/r", gh)
        self.assertIn("line 100", cand["text"])
        self.assertIn(f"line {100 - intake.LOG_LINES + 1}\n", cand["text"])
        self.assertNotIn("line 1\n", cand["text"])
        self.assertEqual("staging", cand["branch"])
        self.assertNotIn(str(Path.home()), cand["text"])  # #1866: a home path and an address never reach the public story
        self.assertNotIn("builder@example.com", cand["text"])
        self.assertIn("~/work/a.py mail (email left out)", cand["text"])

    def test_a_failed_run_keeps_the_stories_it_filed(self):  # #1866
        def held(title):
            return {"verdict": "bug", "at": "2999-01-01T00:00:00Z", "title": title, "body": f"{title}\n\nEpic: #0\n", "fields": {}}
        sig = [intake.signature("drain", f"Close refused: {n}") for n in ("one", "two")]
        intake.seen_path().write_text(json.dumps({"created": self.log.stamp(), "seen": {sig[0]: held("First"), sig[1]: held("Second")}}))
        posted = []

        def gh(args):
            if "POST" in args:
                if posted:
                    raise subprocess.TimeoutExpired(args, 60)  # the second filing times out
                posted.append(args)
                return mock.Mock(returncode=0, stdout=json.dumps({"number": 51}), stderr="")
            return self.gh(args)
        from lib import cmd_dispatch
        with mock.patch.object(cmd_dispatch.batch_project, "with_queue"), mock.patch.object(intake.open_issues, "fetch", return_value=[]), \
                mock.patch.object(intake, "backlog_config", return_value={"repoOwner": "o", "repoName": "r", "errorEpic": 5}), \
                mock.patch.object(intake, "has_backlog_config", return_value=True), mock.patch.object(intake, "ci_candidate", return_value=None):
            with self.assertRaises(subprocess.TimeoutExpired):
                intake.bugs(Path("."), gh=gh, read=lambda *a, **k: {"verdict": "none", "text": ""}, say=lambda *_: None)
        saved = json.loads(intake.seen_path().read_text())["seen"]
        self.assertEqual(51, saved[sig[0]]["story"])
        self.assertNotIn("story", saved[sig[1]])

    def test_an_outside_issue_title_is_left_out_of_the_readers_question(self):  # #1630
        self.run_bugs("")
        self.stop("Close refused: no commit")
        opened = [{"number": n, "title": f"title of {who}", "author_association": who} for n, who in enumerate(("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "NONE"), 20)]
        self.run_bugs("NOT A BUG\nx", opened=opened)
        task = self.prompts[0][0]
        for who in ("OWNER", "MEMBER", "COLLABORATOR"):
            self.assertIn(f"title of {who}", task)
        for who in ("CONTRIBUTOR", "NONE"):
            self.assertNotIn(f"title of {who}", task)

    def test_a_filed_story_that_is_open_counts_as_open_whoever_wrote_it(self):  # #1630
        reason = "Close refused: no commit"
        entry = {"verdict": "bug", "story": 30, "at": "2998-01-01T00:00:00Z"}
        intake.seen_path().write_text(json.dumps({"created": self.log.stamp(), "seen": {intake.signature("drain", reason): entry}}))
        self.stop(reason)
        self.run_bugs("", opened=[{"number": 30, "title": "t", "author_association": "NONE"}])
        self.assertEqual([], self.calls)
        reopened = {"verdict": "bug", "story": 31, "repo": str(intake.OC_ROOT), "at": "2998-01-01T00:00:00Z"}
        intake.seen_path().write_text(json.dumps({"created": self.log.stamp(), "seen": {intake.signature("drain", reason): reopened}}))
        closed = mock.Mock(returncode=0, stdout=json.dumps({"state": "closed", "closed_at": "2998-06-01T00:00:00Z"}), stderr="")
        with mock.patch.object(intake.agent_loop, "origin_of", return_value="me/oc"):  # a story filed in OliverCode's origin reopens there (#1867)
            self.run_bugs("", gh=lambda args: closed if args == ["repos/me/oc/issues/31"] else self.gh(args))
        self.assertEqual([["-X", "PATCH", "repos/me/oc/issues/31", "-f", "state=open"]], [c for c in self.calls if "PATCH" in c])
        self.assertIn("repos/me/oc/issues/31/comments", [c[2] for c in self.calls if "POST" in c])
        # a closed story reopens only for a failure after its closed_at; the one from before the fix stays closed (#1888)
        later = "Close refused: later"
        intake.seen_path().write_text(json.dumps({"created": self.log.stamp(), "seen": {intake.signature("drain", later): {"verdict": "bug", "story": 32, "at": "2998-01-01T00:00:00Z"}}}))
        self.stop(later)  # at 2999-01-01
        for closed_stamp, reopens in (("2999-06-01T00:00:00Z", False), ("2998-06-01T00:00:00Z", True)):
            self.calls.clear()
            stamped = mock.Mock(returncode=0, stdout=json.dumps({"state": "closed", "closed_at": closed_stamp}), stderr="")
            self.run_bugs("", gh=lambda args, s=stamped: s if args == ["repos/o/r/issues/32"] else self.gh(args))
            self.assertEqual(reopens, any("PATCH" in c for c in self.calls), closed_stamp)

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
        from check_story_format import check_body
        for reply in (BODY, BODY.replace("Fit: reuses.\n\n", "")):
            body = intake.story_text(reply, {"branch": "", "sig": "s", "text": "t"}, 5)[1]
            self.assertEqual([], check_body(body, files=True, blocker=True, fit=True))
            self.assertEqual(1, body.count("Fit:"))

    def test_a_staging_ci_story_is_p1_and_others_p2(self):
        self.assertIn("five code files at most, not folders, with their tests and guides listed in the same story", intake.STORY_ASK)
        self.assertIn("Priority: P1.", intake.story_text(BODY, {"branch": "staging", "sig": "s", "text": "t"}, 5)[1])
        self.assertIn("Priority: P2.", intake.story_text(BODY, {"branch": "", "sig": "s", "text": "t"}, 5)[1])


class TestIntakeWritesAreCounted(unittest.TestCase):
    """#1693: each write bug intake or repair filing sends through gh_api is recorded, never refused, and a read records nothing."""

    def setUp(self):
        self.home = temp_dir(self)
        p = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_GH_LANE": ""})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(intake.subprocess, "run", return_value=mock.Mock(returncode=0, stdout='{"number": 7, "state": "open"}', stderr=""))
        self.sent = p.start()
        self.addCleanup(p.stop)

    def test_a_create_a_reopen_and_a_comment_each_record_one_write_and_a_read_none(self):
        self.assertEqual("open", intake.epic_state("o/r", 5))
        self.assertEqual([], recorded_writes(self.home))
        with mock.patch.object(intake, "backlog_config", return_value={}), mock.patch("lib.cmd_dispatch.batch_project.with_queue"):
            self.assertEqual(7, intake.file_story("o/r", Path("."), "t", "b", intake.gh_api))
        self.assertEqual(1, len(recorded_writes(self.home)))
        intake.gh_api(["-X", "PATCH", "repos/o/r/issues/7", "-f", "state=open"])
        self.assertEqual(2, len(recorded_writes(self.home)))
        intake.gh_api(["-X", "POST", "repos/o/r/issues/7/comments", "-f", "body=This failure came back"])
        self.assertEqual(3, len(recorded_writes(self.home)))

    def test_at_the_cap_or_the_drains_share_the_write_is_sent_and_recorded_in_its_lane(self):
        for lane, seeded, kind in (("", [time.time() - 120] * 250, float), ("drain", [int(time.time()) - 120] * 150, int)):
            with self.subTest(lane=lane):
                (self.home / "gh-writes.json").write_text(json.dumps(seeded))
                self.sent.reset_mock()
                intake.gh_api(["repos/o/r/issues/7/comments", "-f", "body=x"], lane=lane)
                self.assertEqual((1, len(seeded) + 1), (self.sent.call_count, len(recorded_writes(self.home))))
                self.assertEqual({kind}, {type(t) for t in recorded_writes(self.home)})


class TestSlowValidation(unittest.TestCase):
    """A repo whose newest 3 counted drain validations each run past its budget gets one speed story for that budget, with no model call (#1640, #1718)."""

    def setUp(self):
        home = temp_dir(self)
        self.settings = home / "local.json"
        self.settings.write_text('{"engineBranch": "staging"}')
        p = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home), "OLIVERCODE_FAILURE_LOG": str(home / "failures.log"),
                                         "OLIVERCODE_LOCAL_CONFIG": str(self.settings)})
        p.start()
        self.addCleanup(p.stop)
        _own_origin(self)
        self.home = home
        self.root = temp_dir(self) / "r"  # the run log names the repo by its folder's name
        self.root.mkdir()
        self.cfg = {"repoOwner": "o", "repoName": "r", "errorEpic": 5}
        self.timings = {"tests/test_a.py": 12.34, "tests/test_b.py": 40.0}
        self.calls, self.queued = [], []
        self.replies = {"repos/o/r/issues/5": mock.Mock(returncode=0, stdout=json.dumps({"state": "open"}), stderr="")}
        q = mock.patch.object(intake.smoke_runner, "load_timings", side_effect=lambda root: self.timings)
        q.start()
        self.addCleanup(q.stop)

    @staticmethod
    def drain(n, seconds, repo="r"):
        """A drain build's validating row and its landing row, whose seconds are the validation's."""
        return [{"story": f"story-{n}", "repo": repo, "stage": "validating"},
                {"story": f"story-{n}", "repo": repo, "stage": "landing", "seconds": seconds}]

    @staticmethod
    def reader(n, slug="o/r"):
        return {"story": f"story-{n}-review", "slug": slug, "round": 1}

    def slow(self, rows, cfg=None):
        with mock.patch.object(intake, "backlog_config", return_value=cfg or self.cfg):
            return intake.slow_validation(self.root, rows)

    def keep(self, *seconds):
        """The run log holds one drain validation of each of SECONDS, 400, 350 and 500 unless given."""
        rows = [r for n, s in enumerate(seconds or (400, 350, 500), 1) for r in self.drain(n, s)]
        (self.home / "run-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def gh(self, args):
        if args[0] in self.replies:
            return self.replies[args[0]]
        if reply := access(args):
            return reply
        self.calls.append(args)
        return mock.Mock(returncode=0, stdout=json.dumps({"number": 76 + len(self.calls)}), stderr="")

    def bugs(self, opened=()):
        """(stories filed, lines said, stderr) of one bug intake run, which must start no reader."""
        said, read = [], mock.Mock()
        with mock.patch.object(intake.open_issues, "fetch", return_value=None if opened is None else list(opened)), \
                mock.patch.object(intake, "backlog_config", return_value=self.cfg), mock.patch.object(intake, "has_backlog_config", return_value=True), \
                mock.patch.object(intake, "ci_candidate", return_value=None), mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err, \
                mock.patch("lib.cmd_dispatch.batch_project.with_queue", side_effect=lambda change: self.queued.extend(change([])[1])):
            filed = intake.bugs(self.root, gh=self.gh, read=read, say=said.append)
        read.assert_not_called()
        return filed, said, err.getvalue()

    def body(self) -> str:
        return next(a for a in self.calls[-1] if a.startswith("body=")).removeprefix("body=")

    def test_three_over_budget_gives_the_times_the_budget_and_the_slowest_parts(self):  # over budget
        rows = self.drain(1, 400) + self.drain(2, 350) + self.drain(3, 500)
        self.assertEqual({"repo": "r", "times": [400, 350, 500], "budget": 300, "budget_from": "the default; validationBudgetSeconds in the backlog config overrides it",
                          "slowest": ["tests/test_b.py at 40.0s", "tests/test_a.py at 12.3s"]}, self.slow(rows))

    def test_over_budget_files_one_story_with_its_card_and_starts_no_model_session(self):  # over budget
        from check_story_format import check_body
        self.keep()
        filed, said, err = self.bugs()
        self.assertEqual((1, 1, ""), (filed, len(said), err))
        for part in ("r validation is slow", "at least 350s", "300s budget", "The slowest part is tests/test_b.py at 40.0s.", "Filed as speed story #77."):
            self.assertIn(part, said[0])
        self.assertEqual(["-X", "POST", "repos/o/r/issues"], self.calls[0][:3])
        self.assertEqual(1, len(self.calls))
        self.assertEqual({"status": "Ready", "priority": "P1", "size": "S"}, self.queued[0]["issues"][0]["fields"])
        body = self.body()
        for part in ("Epic: #5\n", "Priority: P1. Size: S.", "Budget: 300s, from the default", "400s, 350s, 500s.", "tests/test_b.py at 40.0s, tests/test_a.py at 12.3s.",
                     "named below are made to run faster", "recorded before and after", "every test and assertion is kept",
                     "does not require reaching the budget", "(speed:o/r:300)"):
            self.assertIn(part, body)
        self.assertNotIn("Files area", body)
        self.assertNotIn("older", body)
        self.assertEqual([], check_body(body, files=False, blocker=True, line_numbers=True, fit=True, new=True))
        self.assertEqual(["Files area"], [part for part, _ in check_body(body, files=True, blocker=True, fit=True, new=True)])
        record = json.loads(intake.seen_path().read_text())["seen"]["speed:o/r:300"]
        self.assertEqual((77, True), (record["story"], bool(record["filed_on"])))
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_a.py").write_text("")
        _, with_tests = intake.speed_story_text({"repo": "r", "times": [400], "budget": 300, "budget_from": "the default", "slowest": []}, self.root, "speed:o/r:300")
        self.assertNotIn("overlap", with_tests)
        self.assertIn("every test and assertion is kept", with_tests)

    def test_the_card_update_sends_against_a_config_with_or_without_work_type(self):  # over budget
        from lib import cmd_dispatch
        self.keep()
        field = lambda *options: {"id": "F", "options": {o: o for o in options}}
        base = {"status": field("Ready"), "priority": field("P1"), "size": field("S")}
        for fields, work_type in ((base, {}), ({**base, "workType": field("Story")}, {"workType": "Story"})):
            with self.subTest(work_type=work_type):
                self.cfg, self.queued = {**self.cfg, "projectId": "P", "fields": fields}, []
                intake.seen_path().unlink(missing_ok=True)
                self.bugs()
                queued = self.queued[0]["issues"][0]["fields"]
                self.assertEqual({"status": "Ready", "priority": "P1", "size": "S", **work_type}, queued)
                sent = cmd_dispatch.batch_project.mutation_updates(self.queued[0]["cfg"], [("item", k, v) for k, v in queued.items()])
                self.assertEqual(len(queued), sent.count("updateProjectV2ItemFieldValue"))

    def test_the_story_names_five_modules_at_most_or_none_and_an_older_runner_copy(self):  # over budget
        self.keep()
        self.timings = {f"tests/test_{n}.py": float(n) for n in range(1, 8)}
        runner = self.root / "scripts" / "smoke_runner.py"
        runner.parent.mkdir()
        runner.write_text("# an older runner\n")
        with mock.patch("lib.gitfiles.shipped", return_value=True):
            self.bugs()
        body = self.body()
        self.assertIn("test_7.py at 7.0s", body)
        self.assertIn("test_3.py at 3.0s.", body)
        self.assertNotIn("test_2.py", body)
        self.assertIn("scripts/smoke_runner.py is an older copy", body)
        intake.seen_path().unlink()
        self.timings = {}
        self.bugs()
        self.assertIn("test runner saved: none recorded.", self.body())

    def test_one_story_for_each_budget_whether_it_is_open_or_closed(self):  # once for each budget
        self.keep()
        self.assertEqual(1, self.bugs()[0])
        self.keep(900, 900, 900)  # a later rise, and the story is closed: it is not among the open ones
        filed, said, err = self.bugs()
        self.assertEqual((0, 1, "", 1), (filed, len(said), err, len(self.calls)))
        self.cfg = {**self.cfg, "validationBudgetSeconds": 600}
        self.assertEqual(1, self.bugs()[0])
        self.assertIn("(speed:o/r:600)", self.body())

    def test_an_open_issue_carrying_the_signature_counts_as_filed(self):  # once for each budget
        self.keep()
        self.assertEqual(0, self.bugs([{"number": 9, "title": "t", "body": "Found by bug intake (speed:o/r:300)."}])[0])
        self.assertEqual([], self.calls)
        self.assertEqual(1, self.bugs([{"number": 9, "title": "t", "body": "Found by bug intake (speed:o/r:3000)."}])[0])  # another budget's

    def test_an_open_slowdown_story_for_the_test_run_covers_it(self):  # already covered
        self.keep()
        rise = "slowdown:o/r:test run"
        self.assertEqual(0, self.bugs([{"number": 9, "title": "t", "body": f"Found by bug intake ({rise}):"}])[0])  # filed on any computer
        named = {"verdict": "covered", "story": 12}
        intake.seen_path().write_text(json.dumps({"created": "2000", "seen": {rise: named}}))
        self.assertEqual(0, self.bugs([{"number": 12, "title": "t", "body": ""}])[0])
        self.assertEqual([], self.calls)
        self.assertEqual(1, self.bugs()[0])  # once it is closed

    def test_a_slowdown_story_filed_in_olivercodes_origin_covers_it_while_open(self):  # already covered
        self.keep()
        entry = {"verdict": "regression", "story": 12, "repo": str(intake.OC_ROOT)}
        intake.seen_path().write_text(json.dumps({"created": "2000", "seen": {"slowdown:o/r:test run": entry}}))
        reply = lambda code, state: mock.Mock(returncode=code, stdout=json.dumps({"state": state}), stderr="")
        with mock.patch.object(intake.agent_loop, "origin_of", return_value="me/oc"):
            self.replies["repos/me/oc/issues/12"] = reply(0, "open")
            self.assertEqual((0, ""), self.bugs()[::2])
            self.replies["repos/me/oc/issues/12"] = reply(1, "")
            self.assertIn("No speed story was filed: the slowdown check's story could not be read.", self.bugs()[2])
            self.assertEqual([], self.calls)
            self.replies["repos/me/oc/issues/12"] = reply(0, "closed")
            self.assertEqual(1, self.bugs()[0])

    def test_with_nowhere_to_file_one_line_says_why_and_a_later_run_files(self):  # nowhere to file
        self.keep()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        spent = {str(i): {"verdict": "bug", "story": i, "filed_on": today} for i in range(intake.DAILY_CAP)}
        epic = "repos/o/r/issues/5"
        cases = (("add the errorEpic key", {"repoOwner": "o", "repoName": "r"}, {}, {}, []),
                 ("the day's limit of 3 filed stories is spent", self.cfg, spent, {}, []),
                 ("GitHub could not be read", self.cfg, {}, {}, None),
                 ("its errorEpic could not be read", self.cfg, {}, {epic: mock.Mock(returncode=1, stdout="", stderr="HTTP 500")}, []),
                 ("GitHub did not create the issue", self.cfg, {}, {"-X": mock.Mock(returncode=1, stdout="", stderr="")}, []))
        for why, cfg, seen, replies, opened in cases:
            with self.subTest(why=why):
                intake.seen_path().write_text(json.dumps({"created": "2000", "seen": seen}))
                self.cfg, self.replies = cfg, {epic: mock.Mock(returncode=0, stdout='{"state": "open"}'), **replies}
                filed, said, err = self.bugs(opened)
                self.assertEqual((0, [], 1), (filed, said, len(err.splitlines())))
                self.assertIn("No speed story was filed: ", err)
                self.assertIn(why, err)
                self.assertEqual(([], []), (self.calls, self.queued))
                self.assertNotIn("speed:o/r:300", intake.seen_path().read_text())
        self.cfg, self.replies = {"repoOwner": "o", "repoName": "r", "errorEpic": 5}, {epic: mock.Mock(returncode=0, stdout='{"state": "open"}')}
        self.assertEqual(1, self.bugs()[0])

    def test_within_budget_or_under_three_counted_times_says_nothing(self):  # within budget
        self.assertIsNone(self.slow(self.drain(1, 400) + self.drain(2, 200) + self.drain(3, 500)))  # one of the 3 is within budget
        self.assertIsNone(self.slow(self.drain(1, 400) + self.drain(2, 400)))  # fewer than 3 exist
        self.assertIsNone(self.slow([]))
        for seconds in ((400, 200, 500), (400, 400)):
            with self.subTest(seconds=seconds):
                self.keep(*seconds)
                self.assertEqual((0, [], ""), self.bugs())
                self.assertEqual([], self.calls)

    def test_the_validation_is_the_landing_rows_seconds_and_a_reader_or_another_landing_between_leaves_it_out(self):  # which times count
        self.assertEqual([400], intake.counted_validations(self.drain(1, 400), "r", "o/r"))
        with_reader = [self.drain(1, 0)[0], self.reader(1), self.drain(1, 0)[1]]
        self.assertEqual([], intake.counted_validations(with_reader, "r", "o/r"))
        other_slug = [self.drain(1, 0)[0], self.reader(1, slug="o/other"), self.drain(1, 400)[1]]
        self.assertEqual([400], intake.counted_validations(other_slug, "r", "o/r"))  # a reader of another repo is not this one's
        crossed = [{"story": "story-1", "repo": "r", "stage": "validating"}, {"story": "story-2", "repo": "r", "stage": "validating"},
                   {"story": "story-2", "repo": "r", "stage": "landing", "seconds": 401}, {"story": "story-1", "repo": "r", "stage": "landing", "seconds": 400}]
        self.assertEqual([401], intake.counted_validations(crossed, "r", "o/r"))  # story 2 landed between story 1's rows
        chat = [{"story": "story-3", "repo": "r", "stage": "validating", "runner": "thread"}, {"story": "story-3", "repo": "r", "stage": "landing", "seconds": 900, "runner": "thread"}]
        self.assertEqual([], intake.counted_validations(chat, "r", "o/r"))  # a chat build is not measured
        self.assertEqual([], intake.counted_validations(self.drain(1, 400, repo="other"), "r", "o/r"))  # another repo's rows

    def test_a_timed_count_gives_each_runs_seconds_with_its_landing_time(self):  # #1691
        rows = [{**r, "at": "2026-11-29T10:00:00Z"} for r in self.drain(1, 400)]
        self.assertEqual([(400, "2026-11-29T10:00:00Z", "story-1")], intake.counted_validations(rows, "r", "o/r", timed=True))

    def test_the_slowest_part_is_named_or_not_recorded(self):  # the slowest part
        rows = self.drain(1, 400) + self.drain(2, 400) + self.drain(3, 400)
        self.assertEqual("tests/test_b.py at 40.0s", self.slow(rows)["slowest"][0])
        self.timings = {}
        self.assertEqual([], self.slow(rows)["slowest"])

    def test_the_budget_is_the_config_else_the_usual_time_else_300(self):  # a set budget
        rows = self.drain(1, 100) + self.drain(2, 100) + self.drain(3, 100)
        self.assertEqual(60, self.slow(rows, cfg={**self.cfg, "validationBudgetSeconds": 60})["budget"])
        self.assertIsNone(self.slow(rows))  # 100s is within the 300s default
        self.assertEqual(300, self.slow(self.drain(1, 400) + self.drain(2, 400) + self.drain(3, 400))["budget"])
        self.assertEqual(300, self.slow(self.drain(1, 400) + self.drain(2, 400) + self.drain(3, 400),
                                        cfg={**self.cfg, "validationBudgetSeconds": "fast"})["budget"])
        seen = lambda usual: intake.seen_path().write_text(json.dumps({"created": "2000", "seen": {}, "usual": {"r": usual}}))
        ten = lambda *seconds: [r for n, s in enumerate(seconds) for r in self.drain(n, s)]
        slow = lambda rows, **cfg: self.slow(rows, cfg={**self.cfg, **cfg})
        usual = lambda: json.loads(intake.seen_path().read_text())["usual"]["r"]
        self.assertIsNone(slow(ten(*[134] * 10)))  # 10 counted validations measure the usual time: 134, and 1.25 times it is 170
        self.assertEqual(134, usual())
        found = slow(ten(*[134] * 7, 180, 180, 180))  # the median of the newest 10 is still 134, so the 3 at 180 run past 170
        self.assertEqual((170, "1.25 times the usual 134s on this computer; validationBudgetSeconds in the backlog config overrides it"),
                         (found["budget"], found["budget_from"]))
        seen(134)
        self.assertEqual(130, slow(ten(*[100] * 10, 150, 150, 150))["budget"])  # faster: the usual time is 100 and the budget 130
        self.assertEqual(100, usual())
        seen(134)
        self.assertEqual(170, slow(ten(*[200] * 10, 180, 180, 180))["budget"])  # slower never loosens the 134 record
        self.assertEqual(170, slow(ten(180, 180, 180))["budget"])  # fewer than 10 counted keep the record too
        seen(20)
        self.assertEqual(60, slow(ten(500, 500, 500))["budget"])  # never under 60
        seen(400)
        self.assertEqual(300, slow(ten(500, 500, 500))["budget"])  # never over 300
        self.assertEqual(60, slow(ten(500, 500, 500), validationBudgetSeconds=60)["budget"])  # the config still names its own


class TestOwnRepoOnly(unittest.TestCase):
    """Bug intake sends an issue or a comment only to the repo its checkout comes from and the account can push to (#1744)."""

    def setUp(self):
        home = temp_dir(self)
        settings = home / "local.json"
        settings.write_text('{"engineBranch": "staging"}')  # a maintainer's install, so nothing else keeps a fork out
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home), "OLIVERCODE_FAILURE_LOG": str(home / "failures.log"),
                                                       "OLIVERCODE_LOCAL_CONFIG": str(settings)}))
        self.root = temp_dir(self, resolve=True) / "r"
        (self.root / "docs").mkdir(parents=True)
        self.config = self.root / "docs" / "backlog-config.json"
        self.config.write_text(json.dumps({"repoOwner": "o", "repoName": "r", "errorEpic": 5}))
        scratch_repo(self.root, branch="main")
        rows = [r for n in range(1, 4) for r in TestSlowValidation.drain(n, 400)]
        (home / "run-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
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
        with mock.patch.object(intake.open_issues, "fetch", return_value=[]), mock.patch.object(intake, "ci_candidate", return_value=None), \
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err, mock.patch("lib.cmd_dispatch.batch_project.with_queue"):
            filed = intake.bugs(self.root, gh=gh, read=read, say=lambda *_: None)
        read.assert_not_called()
        return filed, err.getvalue(), [c for c in self.calls if "POST" in c or "PATCH" in c]

    def nothing_sent(self, *said, may=access):
        filed, err, sent = self.bugs(may)
        self.assertEqual((0, [], 1), (filed, sent, len(err.splitlines())), err)
        for part in said:
            self.assertIn(part, err)
        self.assertFalse(intake.seen_path().exists())  # nothing is recorded as read

    def test_a_fork_set_as_maintainer_sends_nothing_and_names_the_config_and_the_command(self):
        self.origin("git@github.com:me/r.git")
        self.nothing_sent(str(self.config), "`olivercode backlog-setup --apply`", "me/r")
        self.assertEqual([], self.calls)

    def test_a_copied_config_or_a_folder_with_no_origin_sends_nothing_and_says_why(self):
        self.nothing_sent("has no origin")
        self.origin("https://github.com/me/other.git")
        self.nothing_sent("origin is me/other, not o/r")
        self.assertEqual([], self.calls)

    def test_a_clone_of_a_repo_the_account_cannot_push_to_sends_nothing(self):
        self.origin("https://github.com/o/r.git")
        self.nothing_sent("cannot push to o/r", "point origin at your own repo", may=lambda args: access(args, push=False))

    def test_an_unread_access_sends_and_records_nothing(self):
        self.origin("https://github.com/o/r.git")
        failed = lambda args: subprocess.CompletedProcess(args, 1, "", "HTTP 502") if access(args) else None
        self.nothing_sent("push access to o/r could not be read: HTTP 502", may=failed)
        self.assertEqual([["repos/o/r"]], self.calls)

    def test_the_users_own_repo_files_as_before_after_one_read_of_its_access(self):
        self.origin("ssh://github.com/O/R.git")
        filed, err, sent = self.bugs()
        self.assertEqual((1, "", 1), (filed, err, len(sent)))
        self.assertEqual(1, self.calls.count(["repos/o/r"]))

    def test_a_repair_story_or_first_run_gap_has_no_destination_without_push_access(self):
        self.origin("https://github.com/o/r.git")
        for push, expected in ((False, None), (True, ("o/r", 5))):
            gh = lambda args, push=push: access(args, push) or mock.Mock(returncode=0, stdout='{"state": "open"}', stderr="")
            with self.subTest(push=push), mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
                self.assertEqual(expected, intake.destination(self.root, self.root, gh))
                self.assertEqual(not push, "cannot push" in err.getvalue())


FIX = "REGRESSION\nProposed fix: scripts/lib/a.py reads every row twice, so read it once.\n" + BODY


class TestSlowdowns(unittest.TestCase):  # #1695
    """A confirmed rise in the kept run log, read by a stub reader in a temporary OliverCode home. Story N lands N hours after START."""

    START = datetime(2026, 11, 20, tzinfo=timezone.utc)
    SIG = "slowdown:o/r:S:building minutes"

    def setUp(self):
        self.home = temp_dir(self)
        self.settings = self.home / "local.json"
        self.settings.write_text('{"engineBranch": "staging"}')
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log"),
                                                       "OLIVERCODE_LOCAL_CONFIG": str(self.settings)}))
        _, self.seed, self.root = _origin_and_clone(self, ["scripts/lib/a.py"])
        _own_origin(self)
        self.cfg = {"repoOwner": "o", "repoName": "r", "errorEpic": 5}
        self.prompts, self.calls, self.queued = [], [], []
        self.epic = mock.Mock(returncode=0, stdout=json.dumps({"state": "open"}), stderr="")

    def at(self, n: int, minute: int = 0) -> str:
        return f"{self.START + timedelta(hours=n, minutes=minute):%Y-%m-%dT%H:%M:%SZ}"

    def story(self, n: int, build: int = 240, check: int = 120, slug: str = "o/r") -> list[dict]:
        def row(name: str, minute: int, seconds: int = 0, **extra):
            return {"commit": "feedc0de", "story": f"story-{n}", "repo": "drain-folder", "slug": slug, "stage": name, "at": self.at(n, minute),
                    "seconds": seconds, **extra}

        session = {"story": f"story-{n}", "round": 1, "model": "opus", "stop": "max_turns" if n == 44 else "end_turn", "input": 1000, "at": self.at(n, 1)}
        stopped = [row("stopped", 2, reason="Held by the fresh reader")] if n == 43 else []
        return [row("claimed", 0, size="S"), row("building", 0), session, *stopped, row("validating", 5, build), row("landing", 7, check), row("landed", 9, 60)]

    def keep(self, numbers=range(45), name: str = "run-log.jsonl", slow_from: int = 30, **slow):
        """The rows of stories NUMBERS, those from SLOW_FROM on built with SLOW (building 360 seconds unless given)."""
        slow = slow or {"build": 360}
        path = self.home / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for n in numbers for r in self.story(n, **(slow if n >= slow_from else {}))), encoding="utf-8")

    def land(self, n: int, subject: str):
        (self.seed / "scripts" / "lib" / "a.py").write_text(f"{n}\n", encoding="utf-8")
        when = self.at(n, 8)
        subprocess.run(["git", "-C", str(self.seed), "commit", "-qam", subject], env=git_env(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when), check=True)
        git(self.seed, "push", "-q", str(self.root.parent / "origin.git"), "main")

    def gh(self, args):
        if reply := access(args):
            return reply
        if args[0] == "repos/o/r/issues/5":
            return self.epic
        self.calls.append(args)
        return mock.Mock(returncode=0, stdout=json.dumps({"number": 77}), stderr="")

    def bugs(self, answer: str = FIX, opened=(), verdict: str = "findings", say=lambda *_: None) -> int:
        def read(task, *a, **k):
            self.prompts.append((task, k["brief"]))
            return {"verdict": verdict, "text": answer}

        from lib import cmd_dispatch
        with mock.patch.object(intake.open_issues, "fetch", return_value=None if opened is None else list(opened)), \
                mock.patch.object(intake, "backlog_config", return_value=self.cfg), mock.patch.object(intake, "has_backlog_config", return_value=True), \
                mock.patch.object(intake, "ci_candidate", return_value=None), \
                mock.patch.object(cmd_dispatch.batch_project, "with_queue", side_effect=lambda change: self.queued.extend(change([])[1])):
            return intake.bugs(self.root, gh=self.gh, read=read, say=say)

    def seen(self) -> dict:
        return json.loads(intake.seen_path().read_text())["seen"] if intake.seen_path().exists() else {}

    def lines(self) -> list[str]:
        return [i["step"] for i in cmd_owner.open_items()]

    def posted(self, ending: str) -> list:
        return [c for c in self.calls if "POST" in c and c[2].endswith(ending)]

    def test_the_reader_gets_the_figures_both_sets_of_stories_and_their_commits_from_the_kept_history(self):
        self.land(3, "Earlier change (#3)")
        self.land(44, "Recent change (#44)")
        self.keep(range(20), "backups/run-log.jsonl.1")
        older = (self.home / "run-log.jsonl.1")
        self.keep(range(20, 30), older.name)
        self.keep(range(30, 45))
        with open(self.home / "run-log.jsonl", "a", encoding="utf-8") as fh:  # another owner's repo of the same name is not this one
            fh.write("".join(json.dumps(r) + "\n" for n in range(100, 115) for r in self.story(n, build=9000, slug="other/r")))
        self.bugs("NOT A BUG\nThe recent stories did more work.")
        self.assertEqual(1, len(self.prompts))
        task, brief = self.prompts[0]
        self.assertEqual(intake.RISE_BRIEF, brief)
        for part in ("building minutes rose: median 6.0 minutes for the newest 15 against 4.0 minutes for the 30 before them", "30 earlier stories",
                     "15 recent stories", "- story #0, 4.0 minutes.", "- story #44, 6.0 minutes. Models: opus. Stop reasons: max_turns.",
                     "Stop reasons: Held by the fresh reader.", "OliverCode commits: feedc0de.", "Recent change (#44): 1 file changed, 1 insertion(+), 1 deletion(-)",
                     "Earlier change (#3): 1 file changed"):
            self.assertIn(part, task)
        self.assertNotIn("#100", task)
        for part in ("REGRESSION", "COVERED #<number>", "NOT A BUG", "harder", "model changed", "busier", "meant to do this",
                     "every scenario has a Given, a When and a Then line, in that order"):
            self.assertIn(part, brief)

    def test_a_regression_files_one_p1_story_in_ready_and_queues_one_line_naming_it(self):
        self.keep()
        self.assertEqual(1, self.bugs())
        filed = self.posted("/issues")
        self.assertEqual(1, len(filed))
        body = next(a for a in filed[0] if a.startswith("body="))
        for part in ("Epic: #5\n", "Priority: P1.", "Root cause: scripts/lib/a.py:1", "read it once"):
            self.assertIn(part, body)
        self.assertEqual({"status": "Ready"}, self.queued[0]["issues"][0]["fields"])
        item, = cmd_owner.open_items()
        self.assertEqual("Slowdown in o/r, S stories, building minutes: 4.0 minutes before, 6.0 minutes now. Filed as story #77. Proposed fix: "
                         "scripts/lib/a.py reads every row twice, so read it once.", item["step"])
        self.assertTrue(item["slowdown"])
        self.assertNotIn("story", item)
        self.assertEqual((77, 240, 360), tuple(self.seen()[self.SIG][k] for k in ("story", "then", "now")))

    def test_a_test_run_rise_adds_every_commit_across_both_runs_and_the_slowest_modules(self):
        self.land(2, "A push that names no story")
        self.keep(check=155)
        with mock.patch.object(intake.smoke_runner, "load_timings", return_value={"test_a": 3.0, "test_b": 40.0}):
            self.bugs()
        task = self.prompts[0][0]
        self.assertIn("test run rose: median 155 seconds", task)
        self.assertIn("Every commit landed across both sets of runs:\n- ", task)
        self.assertIn("A push that names no story: 1 file changed", task)
        self.assertIn("slowest test modules the test runner saved: test_b at 40.0s, test_a at 3.0s", task)
        self.assertIn("slowdown:o/r:test run", self.seen())
        self.assertEqual(["Slowdown in o/r, test run: 120 seconds before, 155 seconds now."], [l.split(" Filed")[0] for l in self.lines()])

    def test_a_covered_rise_comments_the_figures_on_the_open_story_and_the_line_names_it(self):
        self.keep()
        self.assertEqual(0, self.bugs("COVERED #12\nStory 12 caches it.", opened=[{"number": 12, "title": "t"}]))
        comment, = self.posted("/issues/12/comments")
        self.assertIn("median 6.0 minutes", comment[-1])
        self.assertEqual([], self.posted("repos/o/r/issues"))
        self.assertIn("Open story #12 covers it. Story 12 caches it.", self.lines()[0])

    def test_an_explained_rise_makes_no_story_and_no_line_and_keeps_the_reason(self):
        self.keep()
        self.assertEqual(0, self.bugs("NOT A BUG\nThe computer was busier."))
        self.assertEqual(([], []), (self.calls, self.lines()))
        self.assertEqual(("not a bug", "The computer was busier."), (self.seen()[self.SIG]["verdict"], self.seen()[self.SIG]["reason"]))

    def test_a_regression_that_cannot_be_filed_still_reaches_the_owner_with_the_fix_and_why(self):
        def missing_epic():
            del self.cfg["errorEpic"]

        def limit_spent():
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            seen = {str(i): {"verdict": "bug", "story": i, "filed_on": today} for i in range(intake.DAILY_CAP)}
            intake.seen_path().write_text(json.dumps({"created": "2000", "seen": seen}))

        cases = ((missing_epic, FIX, f"add the errorEpic key, set to an epic's issue number, to {self.root / 'docs/backlog-config.local.json'}"),
                 (limit_spent, FIX, "the day's limit of 3 filed stories is spent"),
                 (lambda: None, "REGRESSION\nProposed fix: read it once.\nTitle: t", "the story fails the format check ("))
        self.keep()
        for prepare, answer, why in cases:
            with self.subTest(why=why):
                intake.seen_path().unlink(missing_ok=True)
                cmd_owner.path().unlink(missing_ok=True)
                self.cfg = {"repoOwner": "o", "repoName": "r", "errorEpic": 5}
                prepare()
                self.assertEqual(0, self.bugs(answer))
                line, = self.lines()
                self.assertIn(f"No story was filed: ", line)
                self.assertIn(why, line)
                self.assertIn("read it once", line)
                self.cfg = {"repoOwner": "o", "repoName": "r", "errorEpic": 5}
                self.assertEqual(0, self.bugs(answer))  # nothing is held to file later
                self.assertEqual(([], 1), (self.calls, len(self.lines())))

    def test_a_user_install_files_nothing_for_olivercodes_code_and_still_queues_the_line(self):
        self.settings.write_text("{}")
        self.keep()
        self.assertEqual(0, self.bugs(FIX.replace("Root cause: scripts/lib/a.py:1", "Root cause: scripts/lib/intake.py:1")))
        self.assertEqual([], self.calls)
        self.assertIn("this install files nothing for", self.lines()[0])

    def test_reader_words_that_hold_a_secret_are_left_out_whole_and_the_line_is_still_queued(self):
        for answer in ("REGRESSION\nProposed fix: stop reading password=hunter2 twice.\n" + BODY, "COVERED #12\nIt logs password=hunter2 twice."):
            with self.subTest(answer=answer[:10]):
                intake.seen_path().unlink(missing_ok=True)
                cmd_owner.path().unlink(missing_ok=True)
                self.keep()
                self.bugs(answer, opened=[{"number": 12, "title": "t"}])
                line, = self.lines()
                self.assertIn("(left out, since it looks like it holds a secret)", line)
                self.assertNotIn("unter2", line)

    def test_failures_are_read_before_any_rise(self):
        self.bugs("")  # makes bug-seen.json, so the failures below are new
        self.keep()
        with open(self.home / "run-log.jsonl", "a", encoding="utf-8") as fh:
            for i in "abc":
                fh.write(json.dumps({"story": "story-9", "repo": self.root.name, "stage": "stopped", "reason": f"Close refused: {i}x", "at": "2999-01-01T00:00:00Z"}) + "\n")
        self.prompts.clear()
        self.bugs("NOT A BUG\nx")
        self.assertEqual([intake.BUG_BRIEF] * 3, [b for _, b in self.prompts])
        self.bugs("NOT A BUG\nx")
        self.assertEqual(intake.RISE_BRIEF, self.prompts[-1][1])

    def test_a_lasting_rise_is_read_once_and_reopens_no_story(self):
        self.keep()
        self.bugs()
        self.keep(range(75))  # it lasts past the point where its earlier figures move up with it
        self.calls.clear()
        self.assertEqual(0, self.bugs())
        self.assertEqual((1, [], 1), (len(self.prompts), self.calls, len(self.lines())))

    def test_a_recovered_rise_closes_its_line_and_a_later_one_is_read_again(self):
        self.keep()
        self.bugs()
        self.keep([*range(45), *range(45, 60)], slow_from=30, build=360)
        with open(self.home / "run-log.jsonl", "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r) + "\n" for n in range(60, 75) for r in self.story(n, build=299)))  # under 1.25 times the first 240
        self.bugs()
        self.assertEqual([], self.lines())
        self.assertIn("Recovered: the newest 15 are at 5.0 minutes against 4.0 minutes", cmd_owner.items()[0]["reason"])
        self.assertEqual(1, len(self.prompts))
        with open(self.home / "run-log.jsonl", "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r) + "\n" for n in range(75, 90) for r in self.story(n, build=900)))
        self.bugs()
        self.assertEqual((2, 1), (len(self.prompts), len(self.lines())))

    def test_a_test_run_story_filed_in_the_same_run_leaves_no_speed_story(self):  # #1718
        self.keep(check=155)
        over = {"repo": "r", "times": [400, 400, 400], "budget": 300, "budget_from": "the default", "slowest": []}
        with mock.patch.object(intake, "slow_validation", return_value=over):
            self.assertEqual(1, self.bugs())
        self.assertEqual(1, len(self.posted("/issues")))
        self.assertNotIn("speed:o/r:300", self.seen())

    def test_a_later_reading_with_no_story_keeps_the_earlier_one_on_record(self):  # #1718
        self.keep()
        self.bugs()
        data = json.loads(intake.seen_path().read_text())
        data["seen"][self.SIG]["recovered"] = "2000"
        intake.seen_path().write_text(json.dumps(data))
        self.bugs("NOT A BUG\nThe computer was busier.")
        self.assertEqual(("not a bug", 77), (self.seen()[self.SIG]["verdict"], self.seen()[self.SIG]["story"]))

    def test_with_no_verdict_or_an_unreadable_github_nothing_is_recorded_and_it_is_read_again(self):
        self.keep()
        self.bugs("", verdict="none")
        self.bugs("I could not tell.")
        self.bugs("COVERED #12\nNo open story has that number.")
        self.assertEqual(3, len(self.prompts))
        self.bugs(opened=None)
        self.assertEqual(3, len(self.prompts))
        self.epic = mock.Mock(returncode=1, stdout="", stderr="gh: Server Error (HTTP 500)")
        self.bugs()
        self.assertEqual(({}, [], []), (self.seen(), self.lines(), self.calls))
        self.epic = mock.Mock(returncode=0, stdout=json.dumps({"state": "open"}), stderr="")
        self.assertEqual(1, self.bugs())

    def test_no_confirmed_rise_makes_no_model_call(self):
        self.keep(slow_from=45)
        self.bugs()
        self.assertEqual([], self.prompts)

    def task(self, tokens=(1000,) * 30 + (2000,) * 10, first: int = 0, skill: str | None = "Count the open tickets {daily}."):
        """Runs of scheduled task `nightly` in this test's own home, with its SKILL.md unless SKILL is None."""
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home), "OLIVERCODE_SESSIONS_DIR": str(self.home / "sessions")}))
        scheduled_runs(self.home, "nightly", list(tokens), first=first, model="claude-opus-5-5")
        if skill:
            path = self.home / ".claude" / "scheduled-tasks" / "nightly" / "SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(skill, encoding="utf-8")

    TASK_FIX = "REGRESSION\nProposed fix: its instructions list every ticket twice, so list them once."
    TASK_SIG = "slowdown:task:nightly:tokens per run"

    def test_a_task_rise_reaches_one_reader_and_one_owner_line_with_the_fix_and_makes_no_story(self):  # #1696
        self.task()
        self.assertEqual(0, self.bugs(self.TASK_FIX, opened=[{"number": 12, "title": "An open story"}]))
        (task, brief), = self.prompts
        self.assertEqual(intake.TASK_BRIEF, brief)
        for part in ("scheduled task nightly, tokens per run rose: median 2,000 tokens", "The 30 earlier runs, oldest first:", "The 10 recent runs, oldest first:",
                     "- 2026-11-19 19:00 EST, 1,000 tokens. Models: claude-opus-5-5.", "- 2026-11-21 10:00 EST, 2,000 tokens. Models: claude-opus-5-5.",
                     "SKILL.md:\nCount the open tickets {daily}."):
            self.assertIn(part, task)
        self.assertNotIn("An open story", task)
        self.assertEqual((([], []), ["Slowdown in scheduled task nightly, tokens per run: 1,000 tokens before, 2,000 tokens now. No story was filed, since a task "
                                     "names no repo to file under. Proposed fix: its instructions list every ticket twice, so list them once."]),
                         ((self.calls, self.queued), self.lines()))
        self.assertTrue(cmd_owner.open_items()[0]["slowdown"])

    def test_an_explained_task_rise_makes_no_line_and_keeps_the_reason(self):  # #1696
        self.task()
        self.bugs("NOT A BUG\nThe recent runs found more tickets.")
        self.assertEqual(([], []), (self.calls, self.lines()))
        self.assertEqual("The recent runs found more tickets.", self.seen()[self.TASK_SIG]["reason"])

    def test_a_task_rise_is_read_once_for_every_repo(self):  # #1696
        self.task()
        self.bugs(self.TASK_FIX)
        self.bugs(self.TASK_FIX)
        self.cfg = {"repoOwner": "o", "repoName": "other", "errorEpic": 5}
        self.bugs(self.TASK_FIX)
        self.assertEqual((1, 1), (len(self.prompts), len(self.lines())))

    def test_a_recovered_task_rise_closes_its_line_and_a_later_one_is_read_again(self):  # #1696
        self.task()
        self.bugs(self.TASK_FIX)
        self.task([1249] * 10, first=40)  # inside 1.25 times the 1,000 kept at the first reading
        self.bugs(self.TASK_FIX)
        self.assertEqual([], self.lines())
        self.assertIn("Recovered: the newest 10 are at 1,249 tokens against 1,000 tokens at the first reading.", cmd_owner.items()[0]["reason"])
        self.task([4000] * 10, first=50)
        self.bugs(self.TASK_FIX)
        self.assertEqual((2, 1), (len(self.prompts), len(self.lines())))

    def test_a_task_whose_instructions_cannot_be_read_is_said_and_read_later(self):  # #1696
        self.task(skill=None)
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
            self.bugs(self.TASK_FIX)
        self.assertIn("a slowdown in scheduled task nightly was not read, because its SKILL.md could not be read", err.getvalue())
        self.assertEqual(([], {}), (self.prompts, self.seen()))

    def test_a_kept_log_that_cannot_be_read_is_said_on_stderr(self):
        (self.home / "run-log.jsonl.1").mkdir()
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
            self.bugs()
        self.assertIn("the slowdown check for o/r failed", err.getvalue())
        self.task()
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
            self.bugs(self.TASK_FIX)
        self.assertEqual(1, len(self.lines()))  # the scheduled tasks are still read


if __name__ == "__main__":
    unittest.main()
