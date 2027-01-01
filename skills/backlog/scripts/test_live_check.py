"""Test live_check.py against a scratch installed checkout. No network and no gh.
Run: python3 -m unittest test_live_check   (from this folder)
"""
import shutil
import tempfile
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import git, scratch_repo  # noqa: E402  keeps the machine's git config out of the scratch repos
import live_check as lc


class LiveCheck(unittest.TestCase):
    """live_check: the installed checkout holds the commits, after one update when it is behind (#713)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.n = 0

    def fresh_oc(self):
        """A new, empty installed checkout, isolated so one row's commits and resets cannot leak into another's."""
        self.n += 1
        oc = scratch_repo(self.tmp / f"oc{self.n}", branch="main")
        (oc / "scripts" / "hooks").mkdir(parents=True); (oc / "docs").mkdir()
        (oc / "scripts" / "olivercode").write_text(""); (oc / "docs" / "RULES.md").write_text("")
        self.git(oc, "add", "."); self.git(oc, "commit", "-q", "-m", "base")
        return oc

    def git(self, oc, *a):
        return git(oc, *a).stdout.strip()

    def commit(self, oc, rel, text):
        f = oc / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_text(text)
        self.git(oc, "add", "."); self.git(oc, "commit", "-q", "-m", rel)
        return self.git(oc, "rev-parse", "HEAD")

    def test_live_check(self):
        with self.subTest("a commit the checkout holds passes and is named"):
            oc = self.fresh_oc()
            c = self.commit(oc, "docs/a.md", "x")
            reason, proof = lc.live_check([c], oc, update=lambda o: self.fail("no update needed"))
            self.assertIsNone(reason)
            self.assertIn(c[:10], proof)

        with self.subTest("a checkout that is behind is updated first and then passes"):
            oc = self.fresh_oc()
            c = self.commit(oc, "docs/a.md", "x")
            self.git(oc, "reset", "-q", "--hard", "HEAD~1")
            updated = []
            reason, _ = lc.live_check([c], oc, update=lambda o: (updated.append(o), self.git(oc, "reset", "-q", "--hard", c)))
            self.assertEqual(updated, [oc])
            self.assertIsNone(reason)

        with self.subTest("an ahead checkout refuses before any update runs, named with its fix, and changes nothing (#785)"):
            oc = self.fresh_oc()
            self.git(oc, "update-ref", "refs/remotes/origin/main", self.git(oc, "rev-parse", "HEAD"))
            c = self.commit(oc, "docs/a.md", "x")
            reason, proof = lc.live_check([c], oc, update=lambda o: self.fail("an ahead checkout is not updated"))
            self.assertIn("origin/main lacks", reason)
            self.assertIn("t: docs/a.md", reason)  # the author name and subject of the commit it holds
            self.assertIn("branch olivercode-local", reason)
            self.assertIsNone(proof)

        with self.subTest("a missing installed checkout refuses the close"):
            reason, _ = lc.live_check(["a" * 40], None)
            self.assertIn("$OC", reason)

        with self.subTest("a hook story needs its entry in settings and names it"):
            oc = self.fresh_oc()
            settings = self.tmp / "settings.json"
            for script, entries in (("wip_save.py", ("Stop",)), ("gh_watch.py", ("PostToolUse", "PostToolUseFailure"))):  # a script with two entries has both named
                with self.subTest(script):
                    c = self.commit(oc, f"scripts/hooks/{script}", "x")
                    reason, _ = lc.live_check([c], oc, settings=settings)
                    self.assertIn(f"{script} is not in", reason)
                    lc.claude_settings.install(settings, oc / "scripts" / "hooks")
                    reason, proof = lc.live_check([c], oc, settings=settings)
                    self.assertIsNone(reason)
                    for entry in entries:
                        self.assertIn(f"hook entry {entry} {script}", proof)
                    settings.unlink()
            with self.subTest("a merge commit that brings a hook script still needs its entry"):
                base = self.git(oc, "rev-parse", "HEAD")
                self.git(oc, "checkout", "-q", "-b", "side")
                self.commit(oc, "scripts/hooks/wip_save.py", "y")
                self.git(oc, "checkout", "-q", "-")
                self.commit(oc, "other.txt", "z")
                self.git(oc, "merge", "-q", "--no-ff", "-m", "merge", "side")
                reason, _ = lc.live_check([self.git(oc, "rev-parse", "HEAD")], oc, settings=settings)
                self.assertIn("wip_save.py is not in", reason)

        with self.subTest("a job story needs the job loaded and names its label"):
            oc = self.fresh_oc()
            schedule = 'launchd.schedule(True, "com.olivercode.%s", plist, "a", "b")\n'
            for name, rel, text, loaded, scheduled, reason, proof in (
                    ("named", "scripts/lib/cmd_job.py", 'LABEL = "com.olivercode.demo-job"\ndef schedule(on):\n    return launchd.schedule(on, LABEL, lambda: launchd.job(LABEL, ["x"], "x.out"), "a", "b")\n',
                     {"demo-job"}, {"demo-job"}, None, "launchd job com.olivercode.demo-job is loaded"),
                    ("not loaded", "scripts/lib/cmd_job.py", 'LABEL = "com.olivercode.demo-job"\ndef schedule(on):\n    return launchd.schedule(on, LABEL, lambda: launchd.job(LABEL, ["x"], "x.out"), "a", "b")\n',
                     set(), {"demo-job"}, "com.olivercode.demo-job is not loaded", None),
                    ("test file", "skills/backlog/scripts/test_fake.py", schedule % "fake-job", set(), set(), None, None),
                    ("plist label", "scripts/lib/cmd_plist.py", 'def plist():\n    return {"Label": "com.olivercode.plist-job"}\n', set(), {"plist-job"}, "com.olivercode.plist-job is not loaded", None),
                    ("literal call", "scripts/lib/cmd_plist.py", schedule % "lit-job", set(), {"lit-job"}, "com.olivercode.lit-job is not loaded", None),
                    ("never scheduled", "scripts/lib/cmd_job.py", schedule % "maintain", set(), set(), None, None)):
                with self.subTest(name):
                    c = self.commit(oc, rel, text + f"# {name}\n")
                    got, text_proof = lc.live_check([c], oc, loaded=lambda label: label.removeprefix("com.olivercode.") in loaded,
                                                    scheduled=lambda label: label.removeprefix("com.olivercode.") in scheduled)
                    if reason:
                        self.assertIn(reason, got)
                    else:
                        self.assertIsNone(got)
                        self.assertEqual(proof is not None, "launchd job" in text_proof)
                        if proof:
                            self.assertIn(proof, text_proof)

    def test_a_checkout_that_stays_behind_after_the_update_refuses_the_close(self):
        oc = self.fresh_oc()
        c = self.commit(oc, "docs/a.md", "x")
        self.git(oc, "reset", "-q", "--hard", "HEAD~1")
        reason, proof = lc.live_check([c], oc, update=lambda o: None)
        self.assertIn("even after `olivercode update`", reason)
        self.assertIsNone(proof)

    def test_a_rewritten_commit_passes_only_when_the_checkout_holds_its_patch(self):
        for name, holds_patch in (("rewritten", True), ("different patch", False), ("merge, one side", False), ("merge, both sides", True)):
            with self.subTest(name):
                oc = self.fresh_oc()
                if name.startswith("merge"):
                    self.git(oc, "checkout", "-q", "-b", "side")
                    sides = [self.commit(oc, "docs/a.md", "a"), self.commit(oc, "docs/b.md", "b")]
                    self.git(oc, "checkout", "-q", "main")
                    self.git(oc, "checkout", "-q", "-b", "work")
                    self.git(oc, "merge", "-q", "--no-ff", "-m", "merge", "side")
                    c = self.git(oc, "rev-parse", "HEAD")
                    self.git(oc, "checkout", "-q", "main")
                    self.commit(oc, "docs/c.md", "c")  # a new parent, so each cherry-pick gets a new ID
                    for side in sides[:1 if not holds_patch else 2]:
                        self.git(oc, "cherry-pick", side)
                else:
                    c = self.commit(oc, "docs/a.md", "x")
                    self.git(oc, "reset", "-q", "--hard", "HEAD~1")
                    (oc / "docs" / "a.md").write_text("x" if holds_patch else "y")
                    self.git(oc, "add", "."); self.git(oc, "commit", "-q", "-m", "rewritten")  # a new message gives a new commit ID
                    self.assertNotEqual(self.git(oc, "rev-parse", "HEAD"), c)
                reason, _ = lc.live_check([c], oc, update=lambda o: None)
                self.assertEqual(reason is None, holds_patch)
                if not holds_patch:
                    self.assertIn("olivercode update", reason)
