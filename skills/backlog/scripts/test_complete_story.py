"""Test complete_story.py against fixtures and a fake gh runner. No network and no gh.
Run: python3 -m unittest discover -p "test_*.py"   (from this folder)
"""
import contextlib
import io
import json
import os
import shutil
import tempfile
import subprocess
import unittest
import unittest.mock
from pathlib import Path

# A machine's global git settings, such as a global core.hooksPath, must not reach the temp repos these tests commit in.
# OLIVERCODE_LOCAL_CONFIG keeps a test from reading the machine's real olivercode.local.json (log_action reads engineBranch from it).
os.environ.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "OLIVERCODE_LOCAL_CONFIG": os.devnull})

import complete_story as cs  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
BODY = str(FIX / "story-scenarios.body")


class CompleteStory(unittest.TestCase):
    """complete_story.py closes a story on its builder entry and pushed commits, through a fake gh runner."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.enterContext(unittest.mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home.name}))
        self.copy = Path(home.name) / "board-o-1.json"

    def test_a_completed_story_drops_the_shared_board_copy(self):
        self.copy.write_text("[]")
        self.run_it("builder-only.json")
        self.assertFalse(self.copy.exists())
        self.copy.write_text("[]")
        self.run_it("no-builder.json")  # nothing was written, so the copy stays
        self.assertTrue(self.copy.exists())

    def run_it(self, comments, items="PVTI_1", extra=None, fail=None, failtext="HTTP 422: Validation Failed", pushed=lambda commit, root=None: None, live=None, root_marker=False, subs=(), evidence="3 files, validate.sh exits 0", real=False):
        calls = []

        def runner(args):
            calls.append(args)
            if fail and any(fail in a for a in args):
                return subprocess.CompletedProcess([], 1, "", failtext)
            text = ""
            if any("/sub_issues" in a for a in args):
                text = "\n".join(json.dumps({"number": n, "state": state, "state_reason": reason}) for n, state, reason in subs)
            elif "--slurp" in args:
                text = json.dumps([comments if isinstance(comments, list) else json.loads((FIX / comments).read_text())])
            elif ".body" in args:
                text = Path(BODY).read_text()
            elif any("projectsV2" in a for a in args):
                text = "\n".join(json.dumps(r) for r in (
                    [{"number": 99, "id": "PVTI_other", "repo": ""}, {"number": 54, "id": items, "repo": "https://api.github.com/repos/o/r"}]
                    if items else []))
            return subprocess.CompletedProcess([], 0, text, "")
        # A real text stream, as sys.stdout is from the command line.
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        cfg = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        cfg.write(json.dumps({"repoOwner": "o", "repoName": "r", "projectId": "PVT_x", "projectNumber": 1, "projectOwner": "o",
                              "fields": {"status": {"id": "F1", "options": {"Complete": "OPT_DONE"}}}, **(extra or {})}))
        cfg.close()
        self.addCleanup(os.unlink, cfg.name)
        self.err = io.StringIO()
        # `real` keeps the script's own gh runner, which counts its writes, and fakes only the process it starts
        faked = unittest.mock.patch.object(cs.subprocess, "run", lambda argv, **_: runner(argv[2:])) if real else contextlib.nullcontext()
        with faked:
            code = cs.main(["--story", "54", "--config", cfg.name, "--evidence", evidence],
                           runner=cs.gh_api if real else runner, out=out, err=self.err, pushed=pushed, **({'live': live} if live else {}))
        out.flush()
        return code, out.buffer.getvalue().decode(), [" ".join(c) for c in calls]

    @staticmethod
    def entry(commit, who):
        return {"body": f"Agent action\n- Agent: b\n- Role: builder\n- Commit: {commit}\n- Result: built", "author_association": who}

    def test_an_outside_builder_entry_is_refused_and_nothing_changes(self):  # #1631
        for who in ("NONE", "CONTRIBUTOR", None):  # a bot's comment carries one of these too
            code, text, calls = self.run_it([self.entry("abc1234", who)], pushed=lambda commit, root=None: self.fail(f"{commit} is an outside commit"))
            self.assertEqual(code, 1, who)
            self.assertIn("has no builder entry", text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])

    def test_only_the_own_peoples_commit_is_checked_and_named(self):  # #1631
        checked, named = [], []
        def live(commits, oc, root):
            named.extend(commits)
            return None, f"Live: installed checkout holds {', '.join(commits)}."
        with unittest.mock.patch.object(cs, "is_olivercode", lambda root: True):
            code, text, calls = self.run_it([self.entry("abc1234", "OWNER"), self.entry("def5678", "NONE")],
                                            pushed=lambda commit, root=None: checked.append(commit), live=live)
        self.assertEqual(code, 0, text)
        self.assertEqual((["abc1234"], ["abc1234"]), (checked, named))
        posted = next(c for c in calls if "-f body" in c)
        self.assertIn("abc1234", posted)
        self.assertNotIn("def5678", posted)

    def test_a_builder_entry_by_each_of_the_own_people_closes_the_story_with_its_run_output(self):  # #1631
        for who in ("OWNER", "MEMBER", "COLLABORATOR"):
            code, text, calls = self.run_it([self.entry("abc1234", who)], extra={"closeGateFromIssue": 50}, evidence="Run output:\nOK")
            self.assertEqual(code, 0, text)
            self.assertTrue(any("state=closed" in c for c in calls), who)

    def test_a_held_graphql_share_still_comments_and_closes_and_queues_the_status(self):
        import gh_budget
        gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        code, text, calls = self.run_it("builder-only.json")
        self.assertEqual(code, 0)
        joined = "\n".join(calls)
        self.assertIn("state=closed", joined)
        self.assertIn("-f body=3 files", joined)
        self.assertNotIn("graphql", joined)  # no GraphQL call is made while it is held
        self.assertIn("queued for the GraphQL reset", text)
        queued = (Path(os.environ["OLIVERCODE_HOME"]) / gh_budget.QUEUE).read_text()
        self.assertIn("updateProjectV2ItemFieldValue", queued)
        self.assertIn("OPT_DONE", queued)

    def test_a_held_graphql_share_queues_the_archive_after_the_status_move(self):
        import gh_budget
        gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        self.run_it("builder-only.json")
        rows = (Path(os.environ["OLIVERCODE_HOME"]) / gh_budget.QUEUE).read_text().splitlines()
        self.assertEqual(2, len(rows))
        self.assertIn("updateProjectV2ItemFieldValue", rows[0])
        self.assertIn("archiveProjectV2Item", rows[1])

    def test_each_write_of_a_drains_close_is_recorded_in_its_share_whether_sent_or_queued(self):  # #1693
        import gh_budget
        stamps = Path(os.environ["OLIVERCODE_HOME"]) / "gh-writes.json"
        with unittest.mock.patch.dict(os.environ, {gh_budget.LANE_ENV: "drain"}):
            self.assertEqual(0, self.run_it("builder-only.json", real=True)[0])
            self.assertEqual([int] * 4, [type(t) for t in json.loads(stamps.read_text())])  # comment, close, move, archive
            stamps.unlink()
            gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
            self.run_it("builder-only.json", real=True)
        gh_budget.clear()
        gh_budget.replay(run=lambda argv, cwd: subprocess.CompletedProcess(argv, 0, "", ""))
        self.assertEqual([int] * 4, [type(t) for t in json.loads(stamps.read_text())])  # the move and archive count when replayed

    def test_the_evidence_comment_ends_with_the_close_mark_the_sweep_reads(self):
        code, _, calls = self.run_it("builder-only.json")
        self.assertEqual(code, 0)
        self.assertIn("3 files, validate.sh exits 0\n\nClosed by complete_story.py.", "\n".join(calls).replace("-f body=", ""))

    def test_a_gated_story_with_no_run_output_is_refused_and_one_with_it_closes(self):
        code, text, calls = self.run_it("builder-only.json", extra={"closeGateFromIssue": 50})
        self.assertEqual(code, 1)
        self.assertIn("no run output", text)
        self.assertFalse([c for c in calls if "state=closed" in c])
        code, _, calls = self.run_it("builder-only.json", extra={"closeGateFromIssue": 60})  # story 54 is below the gate
        self.assertEqual(code, 0)

    def test_a_graphql_limit_hit_on_the_status_write_queues_it_after_the_close(self):
        import gh_budget
        code, text, calls = self.run_it("builder-only.json", fail="graphql", failtext="GraphQL: API rate limit exceeded")
        self.assertEqual(code, 0)
        self.assertTrue(any("state=closed" in c for c in calls))
        self.assertIn("queued for the GraphQL reset", text)
        self.assertTrue((Path(os.environ["OLIVERCODE_HOME"]) / gh_budget.QUEUE).read_text().strip())

    def test_a_story_whose_commit_is_not_on_origin_main_is_refused_and_nothing_is_written(self):
        code, text, calls = self.run_it("builder-only.json", pushed=lambda commit, root=None: f"commit {commit} is not on origin/main; push it first: git push origin HEAD:main")
        self.assertEqual(code, 1)
        self.assertIn("not on origin/main", text)
        self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])

    def test_commit_pushed_reads_the_remote_branches_that_contain_the_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t" + chr(64) + "t.test",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t" + chr(64) + "t.test"}
            def git(*a, cwd=tmp):
                return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, env=env, check=True).stdout.strip()
            remote = os.path.join(tmp, "remote"); work = os.path.join(tmp, "work")
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
            subprocess.run(["git", "clone", "-q", remote, work], check=True, capture_output=True, env=env)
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
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t" + chr(64) + "t.test",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t" + chr(64) + "t.test"}
            def git(*a, cwd=tmp):
                return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, env=env, check=True).stdout.strip()
            remote = os.path.join(tmp, "remote"); work = os.path.join(tmp, "work")
            subprocess.run(["git", "init", "-q", "--bare", "-b", "master", remote], check=True)
            subprocess.run(["git", "clone", "-q", remote, work], check=True, capture_output=True, env=env)
            git("commit", "-q", "--allow-empty", "-m", "one", cwd=work)
            git("push", "-q", "origin", "HEAD:master", cwd=work)
            git("fetch", "-q", "origin", cwd=work)
            git("remote", "set-head", "origin", "master", cwd=work)
            self.assertIsNone(cs.commit_pushed(git("rev-parse", "HEAD", cwd=work), work))

    def test_a_commit_on_the_engine_branch_counts_as_pushed_only_for_an_engine_checkout(self):
        """#1330: a story closes on staging; a commit on no remote branch is still refused."""
        import log_action
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t" + chr(64) + "t.test",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t" + chr(64) + "t.test"}
            def git(*a, cwd=tmp):
                return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, env=env, check=True).stdout.strip()
            remote = os.path.join(tmp, "remote"); work = os.path.join(tmp, "work")
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
            subprocess.run(["git", "clone", "-q", remote, work], check=True, capture_output=True, env=env)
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

    def test_a_board_whose_finished_lane_is_named_done_closes_to_done(self):
        code, _, calls = self.run_it("builder-only.json", extra={"fields": {"status": {"id": "F1", "options": {"Done": "OPT_FINISHED"}}}})
        self.assertEqual(code, 0)
        self.assertIn("-f v=OPT_FINISHED", "\n".join(calls))

    def test_complete_writes_only_after_the_builder_check_passes_and_the_item_is_found(self):
        # A failed close names the write that already landed, so a rerun finishes the rest.
        code, _, _ = self.run_it("builder-only.json", fail="state=closed")
        self.assertEqual(code, 1)
        self.assertIn("already done: evidence comment posted", self.err.getvalue())
        code, _, calls = self.run_it("builder-only.json")
        self.assertEqual(code, 0)
        joined = "\n".join(calls)
        for wanted in ("-f i=PVTI_1","-f v=OPT_DONE", "-f body=3 files, validate.sh exits 0", "state=closed"):
            self.assertIn(wanted, joined)
        self.assertEqual(2, joined.count("graphql"))  # a status move and an archive complete a story; the item lookup is REST
        self.assertIn("archiveProjectV2Item", joined)
        writes = lambda cs: [c for c in cs if "PATCH" in c or "mutation" in c or "-f body" in c]
        code, text, calls = self.run_it("builder-only.json")  # a builder entry closes the story, and no QA comment is asked for
        self.assertEqual(code, 0)
        self.assertIn("state=closed", "\n".join(calls))
        self.assertNotIn("QA", text)
        code, text, calls = self.run_it("no-builder.json")  # no builder entry
        self.assertEqual(code, 1)
        self.assertIn("not completed", text)
        self.assertEqual([], writes(calls))
        code, text, calls = self.run_it("builder-only.json", items=None)
        self.assertEqual(code, 1)
        self.assertIn("not on the project board", text)
        self.assertEqual([], writes(calls))

    def test_an_epic_with_every_sub_issue_closed_closes_with_no_builder_entry(self):
        subs = [(7, "closed", "completed"), (8, "closed", "not_planned"), (9, "closed", "duplicate")]
        code, text, calls = self.run_it("no-builder.json", subs=subs, evidence="#8 and #9 were dropped.\nRun output:\nOK")
        self.assertEqual(code, 0, text)
        self.assertTrue(any("state=closed" in c for c in calls))

    def test_an_epic_is_refused_on_an_open_sub_issue_with_or_without_a_builder_entry(self):
        subs = [(7, "closed", "completed"), (12, "open", None)]
        for comments in ("no-builder.json", "builder-only.json"):
            code, text, calls = self.run_it(comments, subs=subs, evidence="Run output:\nOK")
            self.assertEqual(code, 1)
            self.assertIn("open sub-issue #12", text)
            self.assertNotIn("#7", text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])

    def test_an_epic_with_no_builder_entry_needs_a_completed_sub_issue_each_dropped_one_named_and_run_output(self):
        done, dropped = (7, "closed", "completed"), (8, "closed", "not_planned")
        for subs, evidence, wanted in (([dropped], "#8 dropped.\nRun output:\nOK", "no sub-issue closed as completed"),
                                       ([done, dropped], "#80 dropped.\nRun output:\nOK", "does not name #8"),
                                       ([done, dropped], "#8 dropped.", "no run output")):
            code, text, calls = self.run_it("no-builder.json", subs=subs, evidence=evidence)
            self.assertEqual(code, 1, evidence)
            self.assertIn(wanted, text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])

    def test_a_failed_sub_issue_read_refuses_the_close(self):
        code, _, calls = self.run_it("builder-only.json", fail="/sub_issues")
        self.assertEqual(code, 1)
        self.assertIn("cannot read #54", self.err.getvalue())
        self.assertFalse([c for c in calls if "state=closed" in c])

    def test_run_output_that_failed_is_refused_and_the_line_is_quoted(self):
        for evidence in ("Run output:\nRan 3 tests\nFAILED (failures=1)\nmore", "Run output: FAILED (failures=1)"):
            code, text, calls = self.run_it("builder-only.json", evidence=evidence)
            self.assertEqual(code, 1, evidence)
            self.assertIn("`FAILED (failures=1)`", text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])
        for evidence in ("FAILED (before the fix)\nRun output:\nOK", "Run output:\nOK\nthe old run said FAILED (failures=1)"):
            self.assertEqual(0, self.run_it("builder-only.json", evidence=evidence)[0], evidence)

    def test_a_broken_paged_read_falls_back_to_the_one_issue_graphql_lookup(self):
        # The REST read fails partway and never reaches story 54, so its card comes from GraphQL (#1304).
        def runner(args):
            calls.append(args)
            if any("projectsV2" in a for a in args):
                return subprocess.CompletedProcess([], 1, json.dumps({"number": 99, "id": "PVTI_other", "repo": ""}) + "\n", "unexpected end of JSON input")
            if "graphql" in args and any("projectItems" in a for a in args):
                nodes = [{"id": "PVTI_x", "project": {"number": 7}}, {"id": "PVTI_card", "project": {"number": 1}}] if found else []
                return subprocess.CompletedProcess([], 0, json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": nodes}}}}}), "")
            return subprocess.CompletedProcess([], 0, "", "")
        cfg = {"repoOwner": "o", "repoName": "r", "projectNumber": 1, "projectOwner": "o"}
        calls, found = [], True
        self.assertEqual("PVTI_card", cs.item_id(cfg, 54, runner))
        calls, found = [], False
        self.assertIsNone(cs.item_id(cfg, 54, runner))

    def test_an_olivercode_story_closes_only_when_it_is_live_and_the_evidence_names_the_proof(self):
        with unittest.mock.patch.object(cs, "is_olivercode", lambda root: True):
            code, text, calls = self.run_it("builder-only.json", live=lambda c, oc, root: ("the installed checkout lacks abc", None))
            self.assertEqual(code, 1)
            self.assertIn("not completed: the installed checkout lacks abc", text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "-f body" in c])
            code, _, calls = self.run_it("builder-only.json", live=lambda c, oc, root: (None, "Live: hook entry Stop wip_save.py is in settings.json."))
            self.assertEqual(code, 0)
            self.assertTrue(any("Live: hook entry Stop wip_save.py" in c for c in calls))


class LiveCheck(unittest.TestCase):
    """live_check: the installed checkout holds the commits, after one update when it is behind (#713)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t" + chr(64) + "t.test", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t" + chr(64) + "t.test"}
        self.oc = self.tmp / "oc"
        self.oc.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.oc / "scripts" / "hooks").mkdir(parents=True); (self.oc / "docs").mkdir()
        (self.oc / "scripts" / "olivercode").write_text(""); (self.oc / "docs" / "RULES.md").write_text("")
        self.git("add", "."); self.git("commit", "-q", "-m", "base")
        self.settings = self.tmp / "settings.json"

    def git(self, *a):
        return subprocess.run(["git", "-C", str(self.oc), *a], capture_output=True, text=True, env=self.env, check=True).stdout.strip()

    def commit(self, rel, text):
        f = self.oc / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_text(text)
        self.git("add", "."); self.git("commit", "-q", "-m", rel)
        return self.git("rev-parse", "HEAD")

    def test_a_commit_the_installed_checkout_holds_passes_and_is_named(self):
        c = self.commit("docs/a.md", "x")
        reason, proof = cs.live_check([c], self.oc, self.oc, update=lambda oc: self.fail("no update needed"))
        self.assertIsNone(reason)
        self.assertIn(c[:10], proof)

    def test_a_checkout_that_is_behind_is_updated_first_and_then_passes(self):
        c = self.commit("docs/a.md", "x")
        self.git("reset", "-q", "--hard", "HEAD~1")
        updated = []
        reason, proof = cs.live_check([c], self.oc, self.oc, update=lambda oc: (updated.append(oc), self.git("reset", "-q", "--hard", c)))
        self.assertEqual(updated, [self.oc])
        self.assertIsNone(reason)

    def test_a_checkout_that_stays_behind_after_the_update_refuses_the_close(self):
        c = self.commit("docs/a.md", "x")
        self.git("reset", "-q", "--hard", "HEAD~1")
        reason, proof = cs.live_check([c], self.oc, self.oc, update=lambda oc: None)
        self.assertIn("even after `olivercode update`", reason)
        self.assertIsNone(proof)

    def test_an_installed_checkout_ahead_of_origin_refuses_the_close_with_the_fix_and_changes_nothing(self):
        """An ahead checkout is refused before any update runs, and the refusal names its commits and the one fix (#785)."""
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD"))
        c = self.commit("docs/a.md", "x")
        reason, proof = cs.live_check([c], self.oc, self.oc, update=lambda oc: self.fail("an ahead checkout is not updated"))
        self.assertIn("origin/main lacks", reason)
        self.assertIn("t: docs/a.md", reason)  # the author name and subject of the commit it holds
        self.assertIn("branch olivercode-local", reason)
        self.assertIsNone(proof)

    def test_a_missing_installed_checkout_refuses_the_close(self):
        reason, _ = cs.live_check(["a" * 40], None, self.oc)
        self.assertIn("$OC", reason)

    def test_a_hook_story_needs_its_entry_in_settings_and_names_it(self):
        c = self.commit("scripts/hooks/wip_save.py", "x")
        reason, _ = cs.live_check([c], self.oc, self.oc, settings=self.settings)
        self.assertIn("wip_save.py is not in", reason)
        cs.claude_settings.install(self.settings, self.oc / "scripts" / "hooks")
        reason, proof = cs.live_check([c], self.oc, self.oc, settings=self.settings)
        self.assertIsNone(reason)
        self.assertIn("hook entry Stop wip_save.py", proof)

    def test_a_script_with_two_hook_entries_has_both_named(self):
        c = self.commit("scripts/hooks/gh_watch.py", "x")
        cs.claude_settings.install(self.settings, self.oc / "scripts" / "hooks")
        reason, proof = cs.live_check([c], self.oc, self.oc, settings=self.settings)
        self.assertIsNone(reason)
        self.assertIn("hook entry PostToolUse gh_watch.py", proof)
        self.assertIn("hook entry PostToolUseFailure gh_watch.py", proof)

    def test_a_job_story_needs_the_job_loaded_and_names_its_label(self):
        c = self.commit("scripts/lib/cmd_job.py", 'LABEL = "com.olivercode.demo-job"\n'
                        'def schedule(on):\n    return launchd.schedule(on, LABEL, lambda: launchd.job(LABEL, ["x"], "x.out"), "a", "b")\n')
        reason, _ = cs.live_check([c], self.oc, self.oc, loaded=lambda label: False, scheduled=lambda label: True)
        self.assertIn("com.olivercode.demo-job is not loaded", reason)
        reason, proof = cs.live_check([c], self.oc, self.oc, loaded=lambda label: label == "com.olivercode.demo-job", scheduled=lambda label: True)
        self.assertIsNone(reason)
        self.assertIn("launchd job com.olivercode.demo-job is loaded", proof)

    def test_a_label_listed_only_as_register_data_is_not_demanded(self):
        c = self.commit("scripts/lib/features.py", 'FEATURES = {"burndown": _job("com.olivercode.burndown")}\n')
        reason, proof = cs.live_check([c], self.oc, self.oc, loaded=lambda label: self.fail(f"{label} is data, not a job"))
        self.assertIsNone(reason)
        self.assertNotIn("launchd job", proof)

    def test_a_job_built_inside_a_test_file_is_not_demanded(self):
        c = self.commit("skills/backlog/scripts/test_fake.py", 'launchd.schedule(True, "com.olivercode.fake-job", plist, "a", "b")\n')
        reason, _ = cs.live_check([c], self.oc, self.oc, loaded=lambda label: self.fail(f"{label} is a test fixture"))
        self.assertIsNone(reason)

    def test_a_plist_label_or_literal_schedule_call_is_demanded(self):
        c = self.commit("scripts/lib/cmd_plist.py", 'def plist():\n    return {"Label": "com.olivercode.plist-job"}\n'
                        'launchd.schedule(True, "com.olivercode.lit-job", plist, "a", "b")\n')
        reason, _ = cs.live_check([c], self.oc, self.oc, loaded=lambda label: label != "com.olivercode.plist-job", scheduled=lambda label: True)
        self.assertIn("com.olivercode.plist-job is not loaded", reason)
        reason, _ = cs.live_check([c], self.oc, self.oc, loaded=lambda label: label != "com.olivercode.lit-job", scheduled=lambda label: True)
        self.assertIn("com.olivercode.lit-job is not loaded", reason)

    def test_a_job_the_owner_never_scheduled_is_not_demanded(self):
        c = self.commit("scripts/lib/cmd_job.py", 'launchd.schedule(True, "com.olivercode.maintain", plist, "a", "b")\n')
        reason, proof = cs.live_check([c], self.oc, self.oc, loaded=lambda label: self.fail(f"{label} is not scheduled"), scheduled=lambda label: False)
        self.assertIsNone(reason)
        self.assertNotIn("launchd job", proof)
