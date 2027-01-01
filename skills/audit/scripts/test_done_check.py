import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import temp_dir, write_files  # noqa: E402

import done_check


def fake(outputs):
    """A runner that answers by the script name in the command."""
    def run(cmd, cwd, env=None):
        key = " ".join(map(str, cmd)) if isinstance(cmd, list) else cmd
        for needle, (rc, text) in outputs.items():
            if needle in key:
                return rc, text
        return 0, ""
    return run


def repo(case, readme="", accepted=""):
    """A plain folder with a README, and docs/AUDIT-ACCEPTED.md when ACCEPTED is given. It is not a git repo."""
    root = temp_dir(case)
    (root / "docs").mkdir()
    write_files(root, {"README.md": readme, **({"docs/AUDIT-ACCEPTED.md": accepted} if accepted else {})})
    return root


class DoneCheckTest(unittest.TestCase):
    def setUp(self):
        """gh answers come from self.gh_out, by words of the call, through the one door done_check reads GitHub with."""
        self.gh_out, self.gh_calls = {}, []

        def door(args, cwd=None):
            self.gh_calls.append((args, cwd))
            key = " ".join(args)
            rc, text = next((v for k, v in self.gh_out.items() if k in key), (0, ""))
            return unittest.mock.Mock(returncode=rc, stdout=text, stderr="")
        patch = unittest.mock.patch.object(done_check.gh_budget, "run", door)
        patch.start()
        self.addCleanup(patch.stop)

    def names(self, results):
        return {n for n, ok, _ in results if not ok}

    def test_all_clear_with_a_recorded_verdict_is_done(self):
        clean_voice = {"fleet_check": (0, "== Voice\nvoice: no violations found\n")}
        debt_only = {"sweep.py": (0, "debt        scripts/lib/a.py:3  600 s wait limit, raise it when a drain runs longer\n")}
        no_voice_file = {"fleet_check": (0, "voice: skipped, no voice file is configured\n")}
        untested = {"sweep.py": (0, "edge:\nedge        a.py:3  600\nuntested-refusal:\nuntested-refusal a.py:4  Refused: x\n")}
        fail_open = {"sweep.py": (0, "fail-open:\nfail-open   hooks/g.py:3  except handler returns allow\n")}
        notes = {"portability.py": (0, "note            SKILL.md  org-name check had no names\n")}
        for out in ({}, clean_voice, debt_only, no_voice_file, untested, fail_open, notes):
            with self.subTest(out=out):
                self.assertEqual(self.names(done_check.checks(repo(self, "Sharing: portable\n"), run=fake(out))), set())

    def test_missing_verdict_and_a_failing_validation_fail(self):
        root = repo(self)
        (root / "package.json").write_text('{"scripts": {"validate": "x"}}')
        results = done_check.checks(root, run=fake({"validate": (1, "boom\n")}))
        self.assertEqual(self.names(results), {"validation", "sharing verdict recorded"})

    def test_voice_and_sweep_rows_fail(self):
        out = {"fleet_check": (0, "voice: 2 contrast framing\n"),
               "sweep.py": (0, "unused-def  a.py:3  dead\n")}
        self.assertEqual(self.names(done_check.checks(repo(self, "Sharing: portable\n"), run=fake(out))), {"voice", "sweep"})

    def test_a_crashed_missing_or_traceback_helper_fails_its_check(self):
        trace = "Traceback (most recent call last):\n  File x\nKeyError: 'k'\n"
        gone = (2, "python3: can't open file 'x.py'\n")
        cases = (
            ({"fleet_check": (1, trace), "sweep.py": (1, trace), "portability.py": (1, trace)},
             {"voice", "sweep", "portability"}),
            ({"fleet_check": gone, "sweep.py": gone, "portability.py": gone}, {"voice", "sweep", "portability"}),
            ({"sweep.py": (0, "Traceback (most recent call last):\n  File x\nStopIteration\n")}, {"sweep"}),
        )
        for out, failing in cases:
            with self.subTest(out=out):
                self.assertEqual(self.names(done_check.checks(repo(self, "Sharing: portable\n"), run=fake(out))), failing)

    def test_a_sweep_row_for_a_path_with_a_space_matches_its_accepted_row(self):
        out = {"sweep.py": (0, 'orphan      "my dir/a.py"  nothing names it\n')}
        self.assertEqual({"sweep"}, self.names(done_check.checks(repo(self, "Sharing: portable\n"), run=fake(out))))
        root = repo(self, "Sharing: portable\n", 'Accepted: orphan "my dir/a.py" - kept\n')
        self.assertEqual(set(), self.names(done_check.checks(root, run=fake(out))))

    def test_an_accepted_sweep_row_survives_a_line_number_change(self):
        out = {"sweep.py": (0, "unused-def  lib/mod.py:5  dead\n")}
        root = repo(self, "Sharing: portable\n", "Accepted: unused-def lib/mod.py:4 - kept for a hook\n")
        self.assertEqual(set(), self.names(done_check.checks(root, run=fake(out))))

    def test_an_accepted_row_needs_its_reason_and_a_missing_backlog_skill_fails_the_board_check(self):
        out = {"sweep.py": (0, "unused-def  a.py:3  dead\n")}
        self.assertEqual({"sweep"}, self.names(done_check.checks(repo(self, "Sharing: portable\n", "Accepted: unused-def a.py:3\n"), run=fake(out))))
        root = repo(self, "Sharing: portable\n")
        (root / "docs/backlog-config.json").write_text("{}")
        with unittest.mock.patch.object(done_check, "HYGIENE", root / "gone.py"):
            self.assertEqual({"board hygiene"}, self.names(done_check.checks(root, run=fake({}))))

    def test_issue_labels_decide_the_no_open_issue_check(self):
        # (listing, failing names, detail that must appear, detail that must not)
        cases = (
            ("12\tstory\n", {"no open issue"}, None, None),
            ("150\towner-action,story\n", set(), "#150", None),
            ("7\towner-action,program\n", set(), "1 owner action(s)", "program item"),
            ("418\tprogram,epic\n419\tprogram\n", set(), "#418, #419", None),
            ("418\tprogram\n12\tstory\n", {"no open issue"}, None, None),
        )
        for listing, failing, shown, hidden in cases:
            with self.subTest(listing=listing):
                self.gh_out = {"api": (0, listing)}
                results = done_check.checks(repo(self, "Sharing: portable\n"), run=fake({}))
                self.assertEqual(self.names(results), failing)
                detail = dict((n, d) for n, _, d in results)["no open issue"]
                if shown:
                    self.assertIn(shown, detail)
                if hidden:
                    self.assertNotIn(hidden, detail)

    def test_the_tests_run_once_through_the_validation(self):
        calls = []
        def run(cmd, cwd, env=None):
            calls.append(cmd)
            return 0, ""
        root = repo(self, "Sharing: portable\n")
        (root / "package.json").write_text('{"scripts": {"validate": "x"}}')
        done_check.checks(root, run=run)
        self.assertEqual(1, sum("validate" in str(c) for c in calls))

    def test_a_skills_repo_with_no_command_of_its_own_runs_the_drain_default(self):
        root = repo(self, "Sharing: portable\n")
        (root / ".olivercode").mkdir()
        (root / ".olivercode/policy.json").write_text('{"kind": "skills"}')
        (root / "skills/a").mkdir(parents=True)
        (root / "skills/a/SKILL.md").write_text("---\nname: a\ndescription: x\n---\n")
        self.assertIn("validation", self.names(done_check.checks(root, run=fake({"check_skill_structure": (1, "bad\n")}))))

    def test_a_prose_line_is_not_a_sharing_verdict(self):
        self.assertIn("sharing verdict recorded", self.names(done_check.checks(repo(self, "Sharing portable tools are easy to clone.\n"), run=fake({}))))

    def test_a_personal_verdict_needs_its_reason(self):
        self.assertIn("sharing verdict recorded", self.names(done_check.checks(repo(self, "Sharing: personal\n"), run=fake({}))))
        self.assertIn("sharing verdict recorded", self.names(done_check.checks(repo(self, "Sharing: personal -\n- next line\n"), run=fake({}))))
        self.assertNotIn("sharing verdict recorded",
                         self.names(done_check.checks(repo(self, "Sharing: personal - my own notes\n"), run=fake({}))))

    def test_personal_verdict_only_counts_secrets(self):
        out = {"portability.py": (1, "personal-email  1-addresses  x\nhistory-secret  2-commits  y\nsignals: none\nportability: 2 blocker(s)\n")}
        personal = done_check.checks(repo(self, "Sharing: personal - uses my own notes\n"), run=fake(out))
        portable = done_check.checks(repo(self, "Sharing: portable\n"), run=fake(out))
        self.assertIn("portability", self.names(personal))
        self.assertIn("portability", self.names(portable))
        only_email = {"portability.py": (1, "personal-email  1-addresses  x\nportability: 1 blocker(s)\n")}
        self.assertEqual(self.names(done_check.checks(repo(self, "Sharing: personal - mine\n"), run=fake(only_email))), set())

    def test_an_accepted_count_row_hides_only_that_count(self):
        accepted = "Accepted: history-secret 2-commits - revoked\n"
        for printed, hidden in (("2-commits", True), ("3-commits", False)):
            out = {"portability.py": (1, f"history-secret  {printed}  y\n")}
            root = repo(self, "Sharing: personal - mine\n", accepted)
            self.assertEqual("portability" not in self.names(done_check.checks(root, run=fake(out))), hidden, printed)

    def test_epic_must_be_closed(self):
        self.gh_out = {"issue view": (0, '{"state": "OPEN", "body": ""}'), "issue list": (0, "2\n")}
        root = repo(self, "Sharing: portable\n")
        results = done_check.checks(root, epics=[5], run=fake({}))
        self.assertEqual({cwd for _, cwd in self.gh_calls}, {root})  # every gh read runs in the repo
        self.assertEqual(self.names(results), {"epic #5 closed", "no open story under epic #5"})

    def test_a_board_hygiene_finding_or_a_baseline_difference_fails_when_the_repo_has_a_backlog_config(self):
        root = repo(self, "Sharing: portable\n")
        (root / "docs/backlog-config.json").write_text("{}")
        differs = ("kanban baseline: 1 difference(s) from shared/kanban-baseline.json:\n"
                   "  - Status: missing option In Progress. Fix: add In Progress to the Status field.\n")
        cases = (
            ({"check_board_hygiene": (1, "1 finding(s):\n  - [required-fields] #7 has no Size\n")}, "#7 has no Size"),
            ({"--verify-baseline": (1, differs), "check_board_hygiene": (0, "")}, "missing option In Progress"),
        )
        for out, shown in cases:
            with self.subTest(shown=shown):
                results = done_check.checks(root, run=fake(out))
                self.assertEqual(self.names(results), {"board hygiene"})
                self.assertIn(shown, dict((n, d) for n, _, d in results)["board hygiene"])
