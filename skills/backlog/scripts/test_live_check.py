"""Test live_check.py against a scratch installed checkout. No network and no gh.
Run: python3 -m unittest test_live_check   (from this folder)
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_complete_story import GIT_ENV, repo  # also keeps the machine's git config out of the scratch repos
import live_check as lc


class LiveCheck(unittest.TestCase):
    """live_check: the installed checkout holds the commits, after one update when it is behind (#713)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.oc = repo(self.tmp / "oc")
        (self.oc / "scripts" / "hooks").mkdir(parents=True); (self.oc / "docs").mkdir()
        (self.oc / "scripts" / "olivercode").write_text(""); (self.oc / "docs" / "RULES.md").write_text("")
        self.git("add", "."); self.git("commit", "-q", "-m", "base")
        self.settings = self.tmp / "settings.json"

    def git(self, *a):
        return subprocess.run(["git", "-C", str(self.oc), *a], capture_output=True, text=True, env=GIT_ENV, check=True).stdout.strip()

    def commit(self, rel, text):
        f = self.oc / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_text(text)
        self.git("add", "."); self.git("commit", "-q", "-m", rel)
        return self.git("rev-parse", "HEAD")

    def test_a_commit_the_installed_checkout_holds_passes_and_is_named(self):
        c = self.commit("docs/a.md", "x")
        reason, proof = lc.live_check([c], self.oc, update=lambda oc: self.fail("no update needed"))
        self.assertIsNone(reason)
        self.assertIn(c[:10], proof)

    def test_a_checkout_that_is_behind_is_updated_first_and_then_passes(self):
        c = self.commit("docs/a.md", "x")
        self.git("reset", "-q", "--hard", "HEAD~1")
        updated = []
        reason, _ = lc.live_check([c], self.oc, update=lambda oc: (updated.append(oc), self.git("reset", "-q", "--hard", c)))
        self.assertEqual(updated, [self.oc])
        self.assertIsNone(reason)

    def test_a_checkout_that_stays_behind_after_the_update_refuses_the_close(self):
        c = self.commit("docs/a.md", "x")
        self.git("reset", "-q", "--hard", "HEAD~1")
        reason, proof = lc.live_check([c], self.oc, update=lambda oc: None)
        self.assertIn("even after `olivercode update`", reason)
        self.assertIsNone(proof)

    def test_an_installed_checkout_ahead_of_origin_refuses_the_close_with_the_fix_and_changes_nothing(self):
        """An ahead checkout is refused before any update runs, and the refusal names its commits and the one fix (#785)."""
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD"))
        c = self.commit("docs/a.md", "x")
        reason, proof = lc.live_check([c], self.oc, update=lambda oc: self.fail("an ahead checkout is not updated"))
        self.assertIn("origin/main lacks", reason)
        self.assertIn("t: docs/a.md", reason)  # the author name and subject of the commit it holds
        self.assertIn("branch olivercode-local", reason)
        self.assertIsNone(proof)

    def test_a_missing_installed_checkout_refuses_the_close(self):
        reason, _ = lc.live_check(["a" * 40], None)
        self.assertIn("$OC", reason)

    def test_a_hook_story_needs_its_entry_in_settings_and_names_it(self):
        for script, entries in (("wip_save.py", ("Stop",)), ("gh_watch.py", ("PostToolUse", "PostToolUseFailure"))):  # a script with two entries has both named
            with self.subTest(script):
                c = self.commit(f"scripts/hooks/{script}", "x")
                reason, _ = lc.live_check([c], self.oc, settings=self.settings)
                self.assertIn(f"{script} is not in", reason)
                lc.claude_settings.install(self.settings, self.oc / "scripts" / "hooks")
                reason, proof = lc.live_check([c], self.oc, settings=self.settings)
                self.assertIsNone(reason)
                for entry in entries:
                    self.assertIn(f"hook entry {entry} {script}", proof)
                self.settings.unlink()

    def test_a_job_story_needs_the_job_loaded_and_names_its_label(self):
        schedule = 'launchd.schedule(True, "com.olivercode.%s", plist, "a", "b")\n'
        for name, rel, text, loaded, scheduled, reason, proof in (
                ("named", "scripts/lib/cmd_job.py", 'LABEL = "com.olivercode.demo-job"\ndef schedule(on):\n    return launchd.schedule(on, LABEL, lambda: launchd.job(LABEL, ["x"], "x.out"), "a", "b")\n',
                 {"demo-job"}, {"demo-job"}, None, "launchd job com.olivercode.demo-job is loaded"),
                ("not loaded", "scripts/lib/cmd_job.py", 'LABEL = "com.olivercode.demo-job"\ndef schedule(on):\n    return launchd.schedule(on, LABEL, lambda: launchd.job(LABEL, ["x"], "x.out"), "a", "b")\n',
                 set(), {"demo-job"}, "com.olivercode.demo-job is not loaded", None),
                ("register data", "scripts/lib/features.py", 'FEATURES = {"burndown": _job("com.olivercode.burndown")}\n', set(), set(), None, None),
                ("test file", "skills/backlog/scripts/test_fake.py", schedule % "fake-job", set(), set(), None, None),
                ("plist label", "scripts/lib/cmd_plist.py", 'def plist():\n    return {"Label": "com.olivercode.plist-job"}\n', set(), {"plist-job"}, "com.olivercode.plist-job is not loaded", None),
                ("literal call", "scripts/lib/cmd_plist.py", schedule % "lit-job", set(), {"lit-job"}, "com.olivercode.lit-job is not loaded", None),
                ("never scheduled", "scripts/lib/cmd_job.py", schedule % "maintain", set(), set(), None, None)):
            with self.subTest(name):
                c = self.commit(rel, text + f"# {name}\n")
                got, text_proof = lc.live_check([c], self.oc, loaded=lambda label: label.removeprefix("com.olivercode.") in loaded,
                                                scheduled=lambda label: label.removeprefix("com.olivercode.") in scheduled)
                if reason:
                    self.assertIn(reason, got)
                else:
                    self.assertIsNone(got)
                    self.assertEqual(proof is not None, "launchd job" in text_proof)
                    if proof:
                        self.assertIn(proof, text_proof)
