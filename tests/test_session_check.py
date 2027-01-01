import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, HomeCase, RepoCase, git, load_script, scratch_repo, started, temp_dir

session = load_script("scripts/hooks/session_check.py")
from lib import cli, cmd_found, cmd_install, local_config, maintain, placement  # noqa: E402


class TestUpdateNotice(HomeCase):
    """The session-start line that says the checkout trails its upstream branch (#1285)."""

    def setUp(self):
        super().setUp()
        self.home = Path(os.environ["OLIVERCODE_HOME"])
        self.tmp = temp_dir(self, "olivercode-update-", resolve=True)
        origin = scratch_repo(self.tmp / "origin.git", bare=True, branch="main")
        self.maker = scratch_repo(self.tmp / "maker", branch="main")
        self.commit(self.maker, "base")
        git(self.maker, "push", "-q", str(origin), "main")
        git(self.tmp, "clone", "-q", str(origin), "checkout")
        self.checkout = self.tmp / "checkout"
        self.origin = origin

    def commit(self, repo, name):
        (repo / name).write_text(name)
        git(repo, "add", name)
        git(repo, "commit", "-q", "-m", name)

    def push_and_fetch(self, count):
        for n in range(count):
            self.commit(self.maker, f"c{n}")
        git(self.maker, "push", "-q", str(self.origin), "main")
        git(self.checkout, "fetch", "-q")

    def test_behind_prints_one_line_with_the_count(self):
        self.push_and_fetch(3)
        self.assertEqual(session.update_notes(self.checkout), ["3 OliverCode updates are available. Run `olivercode update`."])

    def test_level_prints_nothing(self):
        self.assertEqual(session.update_notes(self.checkout), [])

    def test_git_failure_or_no_upstream_prints_nothing(self):
        self.assertEqual(session.update_notes(self.tmp / "missing"), [])
        git(self.checkout, "branch", "--unset-upstream")
        self.assertEqual(session.update_notes(self.checkout), [])
        with mock.patch.object(session.subprocess, "run", side_effect=OSError("no git")):
            self.assertEqual(session.update_notes(self.checkout), [])

    def test_headless_session_prints_nothing_and_fetches_nothing(self):
        self.push_and_fetch(2)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}), mock.patch.object(session, "start_fetch") as popen:
            self.assertEqual(session.update_notes(self.checkout), [])
        popen.assert_not_called()
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}), mock.patch.object(cli, "check_python", return_value=["x"]) as check:
            self.assertEqual(session.python_notes(), [])
        check.assert_not_called()
        failed = ["gh_watch.py: SyntaxError: f-string (under Python 3.15, /x/python3.15)"]  # a hook that fails under a newer Python is told, and the check reruns only on a change
        with mock.patch.object(cli, "python_paths", return_value=["/x/python3.15"]) as paths, mock.patch.object(cli, "check_python", return_value=failed) as check:
            first, again = session.python_notes(), session.python_notes()
            paths.return_value = ["/x/python3.15", "/x/python3.16"]
            session.python_notes()
        self.assertEqual((first, 2), (again, check.call_count))
        self.assertTrue(first[0].shown and "gh_watch.py: SyntaxError" in first[0])

    def test_stale_fetch_starts_one_background_fetch_a_day(self):
        fetch_head = self.checkout / ".git" / "FETCH_HEAD"
        fetch_head.write_text("")
        with mock.patch.object(session, "start_fetch") as popen:  # a fresh fetch starts none
            session.update_notes(self.checkout)
        popen.assert_not_called()
        old = fetch_head.stat().st_mtime - 2 * 24 * 3600
        os.utime(fetch_head, (old, old))
        with mock.patch.object(session, "start_fetch") as popen:
            session.update_notes(self.checkout)
            session.update_notes(self.checkout)  # a second session within the day starts none
        popen.assert_called_once_with(self.checkout)
        self.assertTrue((self.home / "update-fetch-attempt").exists())

    def test_start_fetch_detaches_a_quiet_fetch(self):
        with mock.patch.object(session.subprocess, "Popen") as popen:
            session.start_fetch(self.checkout)
        self.assertEqual(popen.call_args.args[0][-2:], ["fetch", "--quiet"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


class TestInstallNotice(unittest.TestCase):
    """The session-start line that says the checkout's setup code changed and install has not run (#1824)."""

    LINE = "OliverCode changed and install has not run. Run `olivercode update`."

    def setUp(self):
        tmp = temp_dir(self, "olivercode-installnote-")
        self.root, self.claude = tmp / "oc", tmp / "claude"
        for name in (*cmd_install.SETUP_FILES, "scripts/other.py", "skills/one/SKILL.md"):
            self.write(name, "first\n")
        for name in cmd_install.SETUP_DEFINITIONS:
            self.write(name, (REPO_ROOT / name).read_text())
        self.claude.mkdir()
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": ""})
        env.start()
        self.addCleanup(env.stop)

    def write(self, name, text):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text)

    def notes(self):
        return session.install_notes(self.claude, self.root)

    def test_payload_routes_a_flagged_note_to_system_message_and_the_rest_to_context_only(self):
        update = "3 OliverCode updates are available. Run `olivercode update`."
        out = session.payload(["OliverCode session check: " + update], [session.Note(update, True)])
        self.assertEqual(update, out["systemMessage"])
        self.assertIn(update, out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("systemMessage", session.payload(["OliverCode session check: other"], ["other"]))
        inside = "Run `git checkout main`, then run `olivercode update`"  # a note that holds the command in its own text is not the update line
        self.assertNotIn("systemMessage", session.payload([inside], [inside]))

    def test_only_a_change_to_what_install_sets_up_prints_the_line_until_install_runs_again(self):
        self.assertEqual([], self.notes())  # never installed
        cmd_install._write_record(self.claude, {})  # an older release's record holds no stamp
        self.assertEqual([self.LINE], self.notes())
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual([], self.notes())
        for name in (*cmd_install.SETUP_FILES, "skills/two/SKILL.md"):
            with self.subTest(name):
                cmd_install._write_record(self.claude, {}, cmd_install.setup_stamp(self.root))
                self.assertEqual([], self.notes())
                self.write(name, "changed\n")
                self.assertEqual([self.LINE], self.notes())
        for name, old, new in (("local_config.py", '"autoCompactWindow": 250_000', '"autoCompactWindow": 160_000'),
                               ("maintain.py", '"Hour": 6,', '"Hour": 7,'),
                               ("cmd_ghreplay.py", 'StartInterval=600', 'StartInterval=900')):
            with self.subTest(new):
                cmd_install._write_record(self.claude, {}, cmd_install.setup_stamp(self.root))
                text = (self.root / "scripts/lib" / name).read_text()
                self.assertIn(old, text)
                self.write(f"scripts/lib/{name}", text.replace(old, new))
                self.assertEqual([self.LINE], self.notes())
        cmd_install._write_record(self.claude, {}, cmd_install.setup_stamp(self.root))
        self.write("scripts/other.py", "changed\n")
        self.write("skills/one/SKILL.md", "changed\n")
        for name in cmd_install.SETUP_DEFINITIONS:
            self.write(name, (self.root / name).read_text() + "\nunrelated = 1\n")
        self.assertEqual([], self.notes())


class TestSessionCheck(RepoCase):
    def setUp(self):
        super().setUp()
        started(self, mock.patch.object(session, "python_notes", return_value=[]))  # this machine's interpreters are not the subject here
        started(self, mock.patch.object(session, "start_fetch"))  # session.notes reads the real checkout's update state
        self.claude = self.tmp / "claude"
        self.claude.mkdir()

    def lagging_checkout(self):
        """self.repo is main, one commit behind origin/main, as a landing leaves a checkout (#823)."""
        git(self.repo, "branch", "-M", "main")
        git(self.repo, "remote", "add", "origin", str(scratch_repo(self.tmp / "origin.git", bare=True, branch="main")))
        for name in ("a", "b"):
            (self.repo / f"{name}.txt").write_text(name)
            git(self.repo, "add", "."); git(self.repo, "commit", "-qm", name)
            git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "reset", "-q", "--hard", "HEAD~1")

    def test_a_clean_lagging_checkout_is_left_alone_at_session_start(self):
        self.lagging_checkout()
        before = git(self.repo, "rev-parse", "HEAD").stdout
        with mock.patch.object(local_config, "OC_ROOT", self.repo), mock.patch.object(maintain, "fast_forward") as ff:
            session.checkout_notes()
        ff.assert_not_called()
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout)

    def test_an_edited_checkout_stays_as_it_is_and_is_named_at_session_start(self):
        self.lagging_checkout()
        (self.repo / "a.txt").write_text("edit")
        with mock.patch.object(local_config, "OC_ROOT", self.repo):
            notes = session.checkout_notes()
        self.assertIn("trails origin/main by 1", notes[0])  # a merged fix that cannot reach the checkout is named (#823)
        self.assertEqual("edit", (self.repo / "a.txt").read_text())

    def test_names_gates_that_git_skips(self):
        self.gates(point_git_at_them=False)
        text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("Commits are refused", text)
        self.assertIn("the gates are not running", text)
        self.assertIn("olivercode sync-hooks", text)
        self.assertIn("core.hooksPath is unset", text)
        self.assertIn("config core.hooksPath .githooks", text)
        git(self.repo, "config", "core.hooksPath", ".git/hooks")  # set, but not to the repo's gates
        text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("never run", text)
        self.assertIn("config core.hooksPath .githooks", text)

    def test_names_old_uncommitted_work_in_a_main_checkout(self):
        old = self.repo / "old.txt"
        old.write_text("x")
        os.utime(old, (time.time() - 12 * 86400,) * 2)
        (self.repo / "fresh.txt").write_text("x")
        with mock.patch.object(session, "checkout_notes", return_value=[]):
            text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("2 uncommitted file(s), the oldest edit 12 days old", text)
        self.assertIn(f"git -C {self.repo} reset -q && git -C {self.repo} checkout -- . && git -C {self.repo} clean -fd", text)
        self.assertNotIn("reset --hard", text)
        self.assertIn(f"git -C {self.repo} worktree add -b story/N WORKTREE origin/main", text)
        self.assertNotIn("takes no commit", text)  # a repo outside the fleet may commit on its main checkout
        with mock.patch.object(session, "checkout_notes", return_value=[]), \
                mock.patch.object(session.main_checkout, "is_main_checkout", return_value=True), \
                mock.patch.object(session.agent_loop, "default_branch", return_value="develop"):
            text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("takes no commit", text)
        self.assertIn("WORKTREE origin/develop", text)
        self.assertIn("olivercode wip save", text)
        self.assertNotIn("commit -m", text)
        old.unlink()  # every changed file is now fresh
        with mock.patch.object(session, "checkout_notes", return_value=[]):
            self.assertNotIn("uncommitted", " ".join(session.notes(self.repo, self.claude)))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s"}):
            cmd_found.command_found(["add", "stale finding"])
            cmd_found.command_found(["add", "fresh finding"])
        rows = [json.loads(line) for line in cmd_found.path().read_text().splitlines()]
        rows[0]["created"] = "2020-01-01T00:00:00+00:00"
        cmd_found.path().write_text("".join(json.dumps(r) + "\n" for r in rows))
        with mock.patch.object(session, "checkout_notes", return_value=[]):
            text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("Finding #1 has been open over 24 hours: stale finding", text)
        self.assertNotIn("fresh finding", text)
        cmd_found.save("build found this", repo="o/r", story=7)  # a build's finding is named with no 24 hour wait
        with mock.patch.object(session, "checkout_notes", return_value=[]):
            self.assertIn("Finding #3 was saved by a build of o/r #7: build found this", " ".join(session.notes(self.repo, self.claude)))
            with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):  # a builder would report it again as its own
                self.assertNotIn("Finding #", " ".join(session.notes(self.repo, self.claude)))
        for n in range(38):
            cmd_found.save(f"audit found {n}", repo="o/r", story=9)  # an audit's 38 findings print one line
        with mock.patch.object(session, "checkout_notes", return_value=[]):
            text = " ".join(session.notes(self.repo, self.claude))
        self.assertIn("38 findings were saved by a build of o/r #9", text)
        self.assertIn("olivercode found list", text)
        self.assertNotIn("audit found 5", text)
        for n in [1, 3, *range(4, 42)]:
            cmd_found.command_found(["done", str(n), "--reason", "no story needed"])
        with mock.patch.object(session, "checkout_notes", return_value=[]):
            text = " ".join(session.notes(self.repo, self.claude))
        self.assertNotIn("Finding #1", text)
        self.assertNotIn("Finding #3", text)

    def test_names_a_repo_with_no_gates(self):
        self.assertIn("no commit gates", " ".join(session.notes(self.repo, self.claude)))

    def test_a_headless_start_runs_no_placement_scan(self):
        self.addCleanup(setattr, session, "checkout_notes", session.checkout_notes)
        session.checkout_notes = lambda: []  # the checkout under test trails origin/main whenever main moves
        with mock.patch.object(placement, "findings", return_value=[]) as scan, mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            session.notes(self.tmp, self.claude)
        scan.assert_not_called()
        with mock.patch.object(placement, "findings", return_value=[]) as scan, mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": ""}):
            session.notes(self.tmp, self.claude)
        scan.assert_called_once()

    def test_says_nothing_when_all_is_well(self):
        self.gates(point_git_at_them=True)
        self.addCleanup(setattr, session, "placement_notes", session.placement_notes)
        session.placement_notes = lambda: []  # this machine's own repos are not the subject here
        self.addCleanup(setattr, session, "checkout_notes", session.checkout_notes)
        session.checkout_notes = lambda: []  # the checkout under test is this worktree, which trails origin/main whenever main moves
        self.assertEqual(session.notes(self.repo, self.claude), [])
        self.assertEqual(session.notes(self.tmp, self.claude), [])  # not a git repo

    def test_names_a_broken_rules_link(self):
        os.symlink(self.tmp / "gone.md", self.claude / "CLAUDE.md")
        self.assertIn("broken link", " ".join(session.notes(self.tmp, self.claude)))
