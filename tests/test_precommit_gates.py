"""Tests for .githooks/pre-commit.

Each gate gets a case that MUST block and a case that MUST pass. The hook reads
staged files from git, so every test copies a template repo that already holds the hook,
stages a fixture, and runs the hook against it. Each class builds its template once.
Nothing touches this checkout.

Every `exit 1` in a gate has a test that fails when it becomes `true`.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from _support import ISOLATION, REPO_ROOT, git, git_env, scratch_repo

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import engine_only, validated  # noqa: E402

HOOK = REPO_ROOT / ".githooks" / "pre-commit"
_SAVED_GIT_ENV = {}


def setUpModule():
    # `git rebase -x` and `git bisect run` export GIT_DIR, which would aim every scratch-repo
    # git call (config, add, commit) at the real checkout. Drop them for the whole module.
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        _SAVED_GIT_ENV[key] = os.environ.pop(key)
    os.environ.update(ISOLATION)


def tearDownModule():
    os.environ.update(_SAVED_GIT_ENV)


class GateHarness(unittest.TestCase):
    """Builds a scratch git repo with the hook installed."""

    HOOK_SOURCE = HOOK
    HOOK_FILE = None  # a subclass names the hook to run, relative to the repo root

    @classmethod
    def setUpClass(cls):
        if cls.HOOK_FILE:
            cls.HOOK_SOURCE = REPO_ROOT / cls.HOOK_FILE
        cls._template_dir = Path(tempfile.mkdtemp(prefix="olivercode-gates-template-"))
        template = scratch_repo(cls._template_dir / "repo")
        hooks = template / ".githooks"
        hooks.mkdir()
        shutil.copy2(cls.HOOK_SOURCE, hooks / "pre-commit")
        (hooks / "pre-commit").chmod(0o755)
        cls._template = template

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._template_dir, ignore_errors=True)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="olivercode-gates-"))
        shutil.rmtree(self.tmp)
        shutil.copytree(self._template, self.tmp, symlinks=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def stage(self, relpath, content):
        self.write(relpath, content)
        git(self.tmp, "add", relpath)

    def write(self, relpath, content):
        path = self.tmp / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def path_without(self, *names):
        """A PATH that holds every tool the real PATH does, minus the commands named, so only a gate's own guard can fail the run."""
        bin_dir = self.tmp / ("without-" + "-".join(names))
        bin_dir.mkdir()
        for entry in os.environ["PATH"].split(os.pathsep):
            if not os.path.isdir(entry):
                continue
            for name in os.listdir(entry):
                target = Path(entry) / name
                if name in names or name.startswith(tuple(f"{n}3" for n in names)) or (bin_dir / name).exists():
                    continue
                if os.access(target, os.X_OK) and not target.is_dir():
                    (bin_dir / name).symlink_to(target)
        return str(bin_dir)

    def run_hook(self, **env_overrides):
        # validate.sh --tree exports OLIVERCODE_SCAN_TREE, and a test must check staged
        # files only. A blocked run here is the harness's own gate test, not a real
        # commit, so it names its own failure log and never reaches the owner's.
        env = {k: v for k, v in os.environ.items() if not k.startswith("OLIVERCODE_")}
        env["OLIVERCODE_FAILURE_LOG"] = str(self.tmp / "failures.log")
        env.update(env_overrides)
        return subprocess.run(
            ["bash", str(self.tmp / ".githooks" / "pre-commit")],
            cwd=self.tmp,
            capture_output=True,
            text=True,
            env=env,
        )

    def assertBlocked(self, gate_hint="", **env):
        result = self.run_hook(**env)
        self.assertNotEqual(
            result.returncode, 0, f"hook should have blocked ({gate_hint}); output:\n{result.stdout}"
        )
        return result

    def assertAllowed(self, **env):
        result = self.run_hook(**env)
        self.assertEqual(
            result.returncode, 0, f"hook should have passed; output:\n{result.stdout}{result.stderr}"
        )
        return result

    def each_verdict(self, rows):
        """Run each (written, committed, staged, exit code, words) row in a fresh copy of the template.

        A written file sits in the worktree unstaged, and a written script is executable."""
        for written, committed, staged, code, words in rows:
            with self.subTest(staged=sorted(staged)):
                self.tearDown()
                self.setUp()
                for rel, body in written.items():
                    self.write(rel, body).chmod(0o755)
                for rel, body in committed.items():
                    self.stage(rel, body)
                if committed:
                    git(self.tmp, "commit", "-q", "--no-verify", "-m", "config")
                for rel, body in staged.items():
                    self.stage(rel, body)
                out = (self.assertAllowed() if code == 0 else self.assertBlocked(str(sorted(staged)))).stdout
                for word in words:
                    self.assertIn(word, out)
                if code != 0:
                    # A BLOCKED line a python print writes must still reach the failure log as the
                    # reason, not the bare "exit N" fallback the log uses when nothing was captured.
                    reason = (self.tmp / "failures.log").read_text().rstrip("\n").split("\t")[-1]
                    self.assertNotEqual(f"exit {code}", reason, out)


LOCAL_FAIL = {".githooks/pre-commit.local": "#!/usr/bin/env bash\nexit 1\n"}
NOTES = {"notes.txt": "Plain notes.\n"}
SUITE = '{"checks": [{"name": "doc rule", "files": ["docs/*.md", "research/*.md"], "command": "bash %s"}]}\n'
PII_EXEMPT = {"docs/PII-GATE.json": '{"exempt": ["fixtures/*"], "reasons": {"fixtures/*": "sample data"}}\n'}
HOME_PATH = 'P = "/Users/' + 'sample/work"\n'
ARCHIVES = ["draft.bak", "draft.tmp", "draft.swp", "draft.swo", "draft.md~"]
# (written, committed, staged, exit code, words): the public hook's archive, repo-local, suite-check and PII gates.
PUBLIC = [
    # Rows with one verdict are staged together, and the gate names each file.
    ({}, {}, dict.fromkeys(ARCHIVES, "x\n"), 1, [f"  {name}\n" for name in ARCHIVES]),
    ({}, {}, {"notes.bak.md": "x\n", "swap.txt": "x\n"}, 0, []),
    ({"check.sh": "#!/usr/bin/env bash\ngrep -q TODO \"$@\" && exit 1; exit 0\n"}, {},
     {"docs/SUITE-CHECKS.json": SUITE % "check.sh", "research/notes.md": "TODO fill this in\n"}, 1, ["suite check doc rule failed"]),
    ({"check.sh": "#!/usr/bin/env bash\nexit 1\n"}, {}, {"docs/SUITE-CHECKS.json": SUITE % "check.sh", **NOTES}, 0, []),
    ({"ok.sh": "#!/usr/bin/env bash\nexit 0\n"}, {}, {"docs/SUITE-CHECKS.json": SUITE % "ok.sh", "docs/clean.md": "Clean text.\n"}, 0, ["Suite checks"]),
    ({}, {}, {"docs/SUITE-CHECKS.json": "{not json"}, 1, []),
    # A committed PII exemption covers its files only, and the commit that adds one does not use it.
    ({}, PII_EXEMPT, {"fixtures/home.py": HOME_PATH}, 0, []),
    ({}, PII_EXEMPT, {"other.py": HOME_PATH}, 1, []),
    ({}, {}, {**PII_EXEMPT, "fixtures/home.py": HOME_PATH}, 1, []),
    ({}, {}, {".githooks/pre-commit": "# an address such as git@github.com is explained here\n"}, 0, []),
    # Removing a fixture home folder joins its neighbours into an address, which the shared search has to find too.
    ({}, {}, {"a.py": 'P = "/Users/' + 'jane.doe2/work"\n',
              "b.py": 'HOME_DIR = "/Users/' + 'jane"\n',
              "docs/mockup-notes.md": "Reach me at jane" + "@example.org\n",
              "tests/join.txt": "a@a.b" + "/home/x/\n"},
     1, [f"BLOCKED: {name} " for name in ("a.py", "b.py", "docs/mockup-notes.md",
                                          "tests/join.txt")]),
]


class TestPublicHook(GateHarness):
    def test_a_link_replaced_by_a_file_is_scanned_and_a_suite_check_needs_python(self):
        os.symlink("target", self.tmp / "link")
        git(self.tmp, "add", "link")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "link")
        (self.tmp / "link").unlink()
        self.stage("link", 'KEY = "sk-' + "a" * 32 + '"\n')
        self.assertIn("secret pattern", self.assertBlocked("type change").stdout)
        self.tearDown()
        self.setUp()
        self.stage("docs/SUITE-CHECKS.json", SUITE % "ok.sh")
        self.assertIn("python3", self.assertBlocked("no python", PATH=self.path_without("python")).stdout)

    def test_each_gate_input_gets_its_verdict(self):
        self.each_verdict(PUBLIC)

    def test_added_code_past_the_lean_baseline_is_refused_and_old_code_passes(self):
        body = "def long():\n" + "    x = 1\n" * 41
        over = "def long():\n" + "    x = 1\n" * 81
        old = "# see (#12)\n" + "y = '" + "a" * 100 + "'\n" + body
        # One run holds every file with one outcome, and the hook names each refused line.
        rows = [
            ({"a.py": "x = 1  # fixed in #2102\n", "b.py": 'def f():\n    """Why (#7)."""\n',
              "a.sh": "echo hi  # see #7\n", "a.ts": "const a = 1; // see (#7)\n",
              "c.py": "y = '" + "a" * 100 + "'\n", "d.py": over},
             ["a.py:1 comment names a story", "b.py:2 comment names a story",
              "a.sh:1 comment names a story", "a.ts:1 comment names a story",
              "c.py:1 line is 106 wide (lineWidth 100",
              "d.py:1 function long is 82 lines (functionLines 40 in docs/LIMITS.json, "
              "over the 80-line cap)"]),
            # Between functionLines and twice it, a function is noted and not refused when
            # noGrowth is true.
            ({"a.py": body, "a.sh": "run() {\n" + "  true\n" * 41 + "}\n"},
             ["NOTE: a.py:1 function long is 42 lines, over functionLines 40",
              "NOTE: a.sh:1 function run is 43 lines, over functionLines 40"]),
            ({"a.py": old}, []),
            # a # or // inside a quoted string is no comment
            ({"a.sh": 'echo "see #123 in log"\n', "b.sh": 'echo "a"#123\n',
              "a.ts": "const a = 'https://x.com/#45';\n"}, None),
        ]
        for files, words in rows:
            with self.subTest(files=sorted(files)):
                self.tearDown()
                self.setUp()
                home = self.tmp / ".git" / "home"
                (home / ".claude").mkdir(parents=True)
                (home / ".claude" / "CLAUDE.md").symlink_to(REPO_ROOT / "CLAUDE.md")
                self.write("docs/LIMITS.json", json.dumps({"noGrowth": True, "functionLines": 40}))
                for rel, text in files.items():
                    self.write(rel, text)
                git(self.tmp, "add", *files)
                if words is None:
                    self.assertAllowed(HOME=str(home))
                elif not words:
                    git(self.tmp, "commit", "-q", "--no-verify", "-m", "past")
                    self.stage("a.py", old + "z = 1\n")
                    self.assertAllowed(HOME=str(home))
                else:
                    note = words[0].startswith("NOTE: ")
                    check = self.assertAllowed if note else self.assertBlocked
                    out = check(HOME=str(home)).stdout
                    for word in words:
                        self.assertIn(word, out)
                    if not note:
                        # The lean-baseline check logs under its own gate name,
                        # not the Archive files gate whose body it runs in.
                        gate = (self.tmp / "failures.log").read_text().rstrip("\n").split("\t")[2]
                        self.assertEqual("Code style", gate)

    def test_long_functions_are_only_noted_when_noGrowth_is_set(self):
        body = "def long():\n" + "    x = 1\n" * 41
        self.write("docs/LIMITS.json", json.dumps({"noGrowth": False, "functionLines": 40}))
        git(self.tmp, "add", "docs/LIMITS.json")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "config")
        home = self.tmp / ".git" / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "CLAUDE.md").symlink_to(REPO_ROOT / "CLAUDE.md")
        self.write("a.py", body)
        git(self.tmp, "add", "a.py")
        out = self.assertAllowed(HOME=str(home)).stdout
        self.assertNotIn("NOTE: a.py:1 function long", out)

    def test_a_storys_long_function_line_lets_it_pass_past_the_80_line_cap(self):
        git(self.tmp, "checkout", "-q", "-b", "story/9")
        self.write("docs/backlog-config.json", json.dumps({"repoOwner": "o", "repoName": "r"}))
        self.write("docs/LIMITS.json", json.dumps({"noGrowth": True, "functionLines": 40}))
        git(self.tmp, "add", "docs/LIMITS.json")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "config")
        path = self.path_without("gh")
        gh = Path(path) / "gh"
        line = "Long function: long, about 90 lines, because it does one job."
        gh.write_text(f"#!/bin/sh\necho '{line}'\n")
        gh.chmod(0o755)
        home = self.tmp / ".git" / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "CLAUDE.md").symlink_to(REPO_ROOT / "CLAUDE.md")
        self.stage("a.py", "def long():\n" + "    x = 1\n" * 81)
        out = self.assertAllowed(HOME=str(home), PATH=path).stdout
        self.assertIn("NOTE: a.py:1 function long is 82 lines", out)
        self.stage("a.py", "def long():\n" + "    x = 1\n" * 91)  # past its declared 90
        self.assertBlocked(HOME=str(home), PATH=path)
        gh.write_text("#!/bin/sh\n")  # a later story declares nothing
        self.write("docs/LIMITS.json",  # a landed story's record covers a later edit
                   json.dumps({"longFunctions": {"long": {"lines": 100}}}))
        self.assertAllowed(HOME=str(home), PATH=path)

    def test_a_broken_claude_symlink_does_not_fall_back_to_a_relative_style_check(self):
        # A readlink failure must not resolve to "." and pick up an unrelated repo_checks.py
        # that happens to sit at that relative path in the repo being committed.
        self.write("scripts/lib/repo_checks.py", "import sys\nsys.exit(1)\n")
        home = self.tmp / ".git" / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "CLAUDE.md").write_text("not a link\n")
        self.stage("a.py", "x = 1\n")
        out = self.assertAllowed(HOME=str(home)).stdout
        self.assertIn("Code style was not checked", out)

    def test_a_merge_is_judged_on_the_lines_its_resolution_adds(self):
        # The other parent's wide line passes the merge; a wide line the resolution adds is refused.
        home = self.tmp / ".git" / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "CLAUDE.md").symlink_to(REPO_ROOT / "CLAUDE.md")
        wide = "w = '" + "a" * 150 + "'\n"
        self.stage("a.py", "x = 1\n")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "base")
        story = git(self.tmp, "branch", "--show-current").stdout.strip()
        git(self.tmp, "checkout", "-q", "-b", "staging")
        self.stage("b.py", wide)
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "engine")
        git(self.tmp, "checkout", "-q", story)
        git(self.tmp, "merge", "-q", "--no-commit", "--no-ff", "staging")
        self.assertAllowed(HOME=str(home))
        self.write("a.py", "x = 1\n" + wide * 3)
        git(self.tmp, "add", "a.py")
        out = self.assertBlocked("merge resolution", HOME=str(home)).stdout
        self.assertIn("BLOCKED: a.py:2 line is 156 wide", out)
        for n in (3, 4):  # one refusal names every wide line, not only the first
            self.assertIn(f"a.py:{n} line is 156 wide", out)

    def test_a_private_repo_named_like_sample_data_blocks_only_under_a_real_owner(self):
        config = self.tmp / "local.json"
        config.write_text(json.dumps({"repoRoot": str(self.tmp / "none"), "privateRepos": {"widgets": str(self.tmp / "w")}}))
        self.stage("docs/sample.md", "A sample repo is acme/widgets.\n")
        self.stage("docs/real.md", "Work on realco/widgets.\n")
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(config)}):
            found = engine_only.personal_findings(self.tmp, ["docs/sample.md", "docs/real.md"])
        self.assertEqual([line.split()[0] for line in found], ["docs/real.md"])

    def test_a_renamed_file_is_scanned(self):
        self.stage("notes.txt", "a plain line of notes that is long enough to be renamed as one file\n")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "notes")
        git(self.tmp, "mv", "notes.txt", "moved.txt")
        with open(self.tmp / "moved.txt", "a", encoding="utf-8") as f:
            f.write("TOKEN=ghp_" + "b" * 36 + "\n")
        git(self.tmp, "add", "moved.txt")
        self.assertBlocked("secret")


# Personal addresses, built at runtime under the reserved .example ending: mine and an outside contributor's.
MINE, THEIRS = "pat" + "@" + "mail.example", "ada" + "@" + "post.example"
NOREPLY = "1+pat" + "@" + "users.noreply.github.com"
EXEMPT = '{"exempt": ["notes/*", "tests/*", ".gitignore"]}\n'


def published(*entries):
    return {"docs/PII-GATE.json": json.dumps({"exempt": ["notes/*"], "publicAddresses": list(entries)}) + "\n"}


class PersonalAddressCases(GateHarness):
    """A scratch repo whose git settings name me with a noreply address, committing through the installed hook."""

    def setUp(self):
        super().setUp()
        for key, value in (("user.name", "Pat Example"), ("user.email", NOREPLY), ("core.hooksPath", ".githooks")):
            git(self.tmp, "config", key, value)

    def past(self, author, *args):
        git(self.tmp, "commit", "-q", "--no-verify", "--allow-empty", "-m", "past", "--author", author, *args)

    def commit(self, *args, **env):
        done = subprocess.run(["git", "commit", "--allow-empty", "-m", "change", *args], cwd=self.tmp,
                              env=git_env(**env), capture_output=True, text=True)
        return done.returncode, done.stdout + done.stderr

    def assertSilentOn(self, out):
        for address in (MINE, THEIRS):
            self.assertNotIn(address.lower(), out.lower())


class TestPersonalAddresses(PersonalAddressCases):
    def test_no_exemption_covers_a_history_address(self):
        paths = ("notes/who.txt", "tests/who.py", ".gitignore")

        def names_each(out):
            for path in paths:
                self.assertIn(f"BLOCKED: {path}:1 holds a personal address", out)

        for config_first in (False, True):
            with self.subTest(config_first=config_first):
                self.tearDown()
                self.setUp()
                self.past(f"Ada <{THEIRS}>")
                self.stage("docs/PII-GATE.json", EXEMPT)
                if config_first:
                    git(self.tmp, "commit", "-q", "--no-verify", "-m", "config")
                for path in paths:
                    self.write(path, f"contact {THEIRS.upper()}\n")
                git(self.tmp, "add", *paths)
                code, out = self.commit()
                self.assertNotEqual(0, code, out)
                names_each(out)
                self.assertSilentOn(out)
                git(self.tmp, "commit", "-q", "--no-verify", "-m", "slipped")
                scan = self.assertBlocked("tree scan", OLIVERCODE_SCAN_TREE="1")
                names_each(scan.stdout)
                self.assertSilentOn(scan.stdout + scan.stderr)
                head = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
                # nothing changed since the passed base
                self.assertAllowed(OLIVERCODE_SCAN_TREE="1", OLIVERCODE_SCAN_BASE=head)
                base = git(self.tmp, "rev-parse", "HEAD~1").stdout.strip()
                self.assertBlocked("changed since base", OLIVERCODE_SCAN_TREE="1",
                                   OLIVERCODE_SCAN_BASE=base)

    def test_the_address_in_user_email_is_searched_for_before_any_commit_uses_it(self):
        self.stage("docs/PII-GATE.json", EXEMPT)
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "config")
        git(self.tmp, "config", "user.email", MINE)
        self.stage("notes/me.txt", MINE + "\n")
        out = self.assertBlocked("user.email").stdout
        self.assertIn("BLOCKED: notes/me.txt:1 holds a personal address", out)
        self.assertSilentOn(out)

    def test_the_config_file_and_other_exempt_content_keep_their_exemption(self):
        self.past(f"Ada <{THEIRS}>")
        self.stage("docs/PII-GATE.json", EXEMPT)
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "config")
        self.stage("notes/other.txt", "write to someone" + "@" + "else.example\n")
        self.stage("docs/PII-GATE.json", EXEMPT.replace("}", f', "note": "{THEIRS}"}}'))
        self.assertAllowed()

    def test_a_personal_committer_is_refused_with_the_fix(self):
        for settings, env in (({"user.email": MINE}, {}), ({}, {"GIT_COMMITTER_EMAIL": THEIRS, "GIT_COMMITTER_NAME": "Ada"})):
            with self.subTest(env=env):
                self.tearDown()
                self.setUp()
                for key, value in settings.items():
                    git(self.tmp, "config", key, value)
                code, out = self.commit(**env)
                self.assertNotEqual(0, code, out)
                for words in ("personal committer", "git config user.email", "noreply", "publicAddresses"):
                    self.assertIn(words, out)
                self.assertSilentOn(out)

    def test_a_personal_author_is_refused_only_when_it_is_mine(self):
        rows = [({}, f"PAT EXAMPLE <{MINE}>", 1),
                ({"user.name": "Pat Example Jr."}, f"Pat Example Jr. <{MINE}>", 1),
                ({}, f"Ada <{THEIRS}>", 0)]
        for settings, author, expected in rows:
            with self.subTest(expected=expected, settings=settings):
                self.tearDown()
                self.setUp()
                for key, value in settings.items():
                    git(self.tmp, "config", key, value)
                code, out = self.commit("--author", author)
                self.assertEqual(expected, min(code, 1), out)
                if expected:
                    self.assertIn("personal author", out)
                    self.assertSilentOn(out)

    def test_an_author_that_equals_user_email_is_refused(self):
        git(self.tmp, "config", "user.email", MINE)
        code, out = self.commit("--author", f"Someone <{MINE.upper()}>", GIT_COMMITTER_EMAIL=NOREPLY)
        self.assertNotEqual(0, code, out)
        self.assertIn("personal author", out)
        self.assertNotIn("committer", out.split("BLOCKED:")[1].splitlines()[0])
        self.assertSilentOn(out)

    def test_amending_another_persons_commit_passes(self):
        self.past(f"Ada <{THEIRS}>")
        code, out = self.commit("--amend")
        self.assertEqual(0, code, out)

    def test_a_published_address_or_domain_passes_every_check(self):
        for entry in (MINE.upper(), "@mail.example"):
            with self.subTest(entry):
                self.tearDown()
                self.setUp()
                self.past(f"Pat Example <{MINE}>")
                for rel, body in published(entry).items():
                    self.stage(rel, body)
                code, out = self.commit()
                self.assertEqual(0, code, out)
                git(self.tmp, "config", "user.email", MINE)
                self.stage("notes/contact.txt", MINE + "\n")
                code, out = self.commit()
                self.assertEqual(0, code, out)
                self.assertEqual(0, self.run_hook(OLIVERCODE_SCAN_TREE="1").returncode)

    def test_an_entry_the_commit_adds_does_not_count_yet(self):
        git(self.tmp, "config", "user.email", MINE)
        for rel, body in published(MINE).items():
            self.stage(rel, body)
        code, out = self.commit()
        self.assertNotEqual(0, code, out)
        self.assertIn("personal committer", out)

    def test_a_tree_scan_refuses_no_identity(self):
        self.past(f"Ada <{THEIRS}>")
        self.stage("notes.txt", "Plain notes.\n")
        git(self.tmp, "config", "user.email", MINE)
        self.assertAllowed(OLIVERCODE_SCAN_TREE="1")


class TestSharedAddressPattern(unittest.TestCase):
    """A check that reads two files and no repository, so it copies no template."""

    def test_the_hooks_share_the_audits_safe_address_pattern(self):
        audit = (REPO_ROOT / "skills/audit/scripts/portability.py").read_text()
        safe = re.search(r'SAFE_EMAIL = re\.compile\(r"([^"]+)"', audit).group(1)
        self.assertIn(f"SAFE='{safe}'", (REPO_ROOT / "core/hooks/pii-rows.sh").read_text())


class TestPersonalAddressPrivateHook(PersonalAddressCases):
    HOOK_FILE = "core/templates/project/pre-commit-private"

    def test_a_private_repo_commits_with_a_personal_address(self):
        git(self.tmp, "config", "user.email", MINE)
        self.stage("notes.txt", MINE + "\n")
        code, out = self.commit()
        self.assertEqual(0, code, out)


class TestPrivateRepoLocalGate(GateHarness):
    """The private variant runs a repo's own .githooks/pre-commit.local after its gates."""

    HOOK_FILE = "core/templates/project/pre-commit-private"

    def test_a_passing_local_gate_lets_the_commit_through_with_all_gates_passed(self):
        self.write(".githooks/pre-commit.local", "#!/usr/bin/env bash\nexit 0\n").chmod(0o755)
        self.stage("notes.txt", NOTES["notes.txt"])
        self.assertIn("All gates passed", self.assertAllowed().stdout)


SKILL = {"s/SKILL.md": "---\nname: s\ndescription: x\n---\n"}
FINDING = {"s/notes.md": "Run pbcopy.\n"}  # a portability finding that no other gate refuses
UNCHECKED = "Portability was not checked"


class PortabilityGateCases:
    """The repo-local step scans each staged skill with the installed audit skill, and an OliverCode checkout with its own."""

    def installed(self, scan=None):
        """A HOME whose audit skill is this checkout's, a copy that holds `scan` alone, or none for ""."""
        home = self.tmp / ".git" / "home"
        audit = home / ".claude" / "skills" / "audit"
        audit.parent.mkdir(parents=True, exist_ok=True)
        if scan is None:
            audit.symlink_to(REPO_ROOT / "skills" / "audit")
        elif scan:
            (audit / "scripts").mkdir(parents=True)
            (audit / "scripts" / "portability.py").write_text(scan)
        return str(home)

    def test_a_staged_finding_is_refused_with_its_fix_also_when_the_working_file_is_clean(self):
        home = self.installed()
        for rel, body in {**SKILL, **FINDING}.items():
            self.stage(rel, body)
        self.write("s/notes.md", "Clean.\n")
        out = self.assertBlocked("portability", HOME=home).stdout
        self.assertRegex(out, r"platform +s/notes.md:1 .*add this line to SKILL.md: `Needs macOS.`")
        self.assertIn("BLOCKED: the skill portability check failed", out)

    def test_a_tree_scan_finds_a_finding_committed_past_the_hook(self):
        home = self.installed()
        for rel, body in {**SKILL, **FINDING}.items():
            self.stage(rel, body)
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "past")
        self.assertAllowed(HOME=home)
        self.assertIn("s/notes.md:1", self.assertBlocked("tree scan", HOME=home, OLIVERCODE_SCAN_TREE="1").stdout)

    def test_the_other_gates_still_run_around_a_clean_skill(self):
        home = self.installed()
        for rel, body in SKILL.items():
            self.stage(rel, body)
        self.assertIn("All gates passed", self.assertAllowed(HOME=home).stdout)
        self.write(".githooks/pre-commit.local", LOCAL_FAIL[".githooks/pre-commit.local"]).chmod(0o755)
        self.assertIn("Repo-local gates", self.assertBlocked("pre-commit.local", HOME=home).stdout)
        self.stage("config.py", 'KEY = "sk-' + "d" * 32 + '"\n')
        self.assertIn("secret pattern", self.assertBlocked("secret", HOME=home).stdout)

    def test_a_repo_with_no_skill_starts_no_scan(self):
        self.stage("notes/SKILL.md.txt", "Run pbcopy.\n")
        self.assertNotIn("Portability", self.assertAllowed(HOME=self.installed()).stdout)

    def test_an_unchanged_skill_in_the_index_starts_the_scan_and_is_not_rescanned(self):
        for rel, body in {**SKILL, **FINDING}.items():
            self.stage(rel, body)
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "past")
        self.stage("notes.txt", "Plain notes.\n")
        self.assertIn("portability: 0 blocker(s)", self.assertAllowed(HOME=self.installed()).stdout)

    def test_a_computer_without_a_current_scan_says_so_and_passes(self):
        for scan in ("", "raise SystemExit(1)\n"):
            with self.subTest(scan=scan):
                self.tearDown()
                self.setUp()
                for rel, body in {**SKILL, **FINDING}.items():
                    self.stage(rel, body)
                self.assertIn(UNCHECKED, self.assertAllowed(HOME=self.installed(scan)).stdout)

    def test_a_computer_without_python_says_so_and_passes(self):
        for rel, body in {**SKILL, **FINDING}.items():
            self.stage(rel, body)
        self.assertIn(UNCHECKED, self.assertAllowed(HOME=self.installed(), PATH=self.path_without("python")).stdout)

    def test_an_olivercode_checkout_runs_its_own_copy(self):
        self.write("scripts/olivercode", "")
        self.write("skills/audit/scripts/portability.py", 'print("own copy --staged")\nraise SystemExit(1)\n')
        for rel, body in SKILL.items():
            self.stage(rel, body)
        self.assertIn("own copy", self.assertBlocked("own copy", HOME=self.installed()).stdout)


class TestPortabilityPublicHook(PortabilityGateCases, GateHarness):
    pass


class TestPortabilityPrivateHook(PortabilityGateCases, GateHarness):
    HOOK_FILE = "core/templates/project/pre-commit-private"


class TestTreeScan(GateHarness):
    """A secret already committed passes a normal run, because nothing is staged, and fails a tree scan."""

    def test_only_a_tree_scan_finds_the_committed_secret(self):
        self.stage("config.py", 'KEY = "sk-' + "d" * 32 + '"\n')
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "x")
        self.assertEqual(0, self.run_hook().returncode)
        result = self.run_hook(OLIVERCODE_SCAN_TREE="1")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("secret pattern", result.stdout)

    def test_scan_base_is_the_merge_base_of_a_story_branch_whose_tree_passed(self):
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp / "home")}))
        self.stage("a.txt", "a\n")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "a")
        base = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
        git(self.tmp, "update-ref", "refs/remotes/origin/main", base)
        git(self.tmp, "checkout", "-q", "-b", "story/1")
        self.assertEqual(validated.scan_base(self.tmp), "")  # no pass on record for the base
        validated.record(self.tmp, git(self.tmp, "rev-parse", f"{base}^{{tree}}").stdout.strip())
        self.assertEqual(validated.scan_base(self.tmp), base)
        git(self.tmp, "checkout", "-q", "-b", "other")
        self.assertEqual(validated.scan_base(self.tmp), "")  # outside a landing
        git(self.tmp, "checkout", "-q", "story/1")
        git(self.tmp, "commit", "-q", "--allow-empty", "--no-verify", "-m", "b")
        git(self.tmp, "update-ref", "refs/remotes/origin/staging", base)
        head = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
        git(self.tmp, "update-ref", "refs/remotes/origin/main", head)
        with mock.patch("lib.agent_loop.default_branch", return_value="staging"):
            self.assertEqual(validated.scan_base(self.tmp), base)  # the engine branch, not main


OWNER = "zorbian" + "quill"  # a made-up author, joined at runtime
# gate: (a value it blocks, the words that name the file)
BLOCKED_VALUES = {
    "secret": ("sk-" + "f" * 32, "BLOCKED: {} matches secret pattern"),
    "pii": ("/Users/" + "sample/work", "BLOCKED: {} contains PII"),
    "owner": (OWNER, "{}:1 names the owner"),
}


class SharedSearchCases:
    """The content gates search the snapshot together and read one by one only the files that search returns."""

    GATES = ("secret", "pii", "owner")

    def setUp(self):
        super().setUp()
        git(self.tmp, "commit", "-q", "--no-verify", "--allow-empty", "-m", "seed", "--author",
            f"{OWNER} <{OWNER}@example.invalid>")

    def shim_path(self, bodies):
        """A PATH that starts with a shell script for each named program. REAL in a body is the program it hides."""
        bin_dir = self.tmp / "shims"
        bin_dir.mkdir(exist_ok=True)
        for name, body in bodies.items():
            script = bin_dir / name
            script.write_text("#!/bin/sh\n" + body.replace("REAL", shlex.quote(shutil.which(name))))
            script.chmod(0o755)
        return str(bin_dir) + os.pathsep + os.environ["PATH"]

    def test_clean_files_add_no_program_launch(self):
        log = self.tmp / "launches"
        path = self.shim_path({name: f'echo {name} >> "{log}"\n'
                                     f'case "$*" in *" -- ./"*) echo shared >> "{log}" ;; esac\nexec REAL "$@"\n'
                               for name in ("awk", "cat", "git", "grep", "python3", "sed", "xargs")})
        runs = []
        for first, end in ((0, 5), (5, 105)):
            for n in range(first, end):
                self.write(f"notes/{n}.txt", "Plain notes.\n")
            git(self.tmp, "add", "notes")
            log.write_text("")
            self.assertAllowed(PATH=path)
            runs.append(Counter(log.read_text().split()))
        self.assertEqual(runs[0]["shared"], self.SEARCHES)
        self.assertEqual(runs[0], runs[1])

    def test_a_link_and_an_awkward_name_are_each_read(self):
        for gate in self.GATES:
            value, words = BLOCKED_VALUES[gate]
            with self.subTest(gate):
                self.tearDown()
                self.setUp()
                names = ["-", "-lead.txt", "two words.txt"]
                for name in names:
                    self.write(name, value + "\n")
                os.symlink(value, self.tmp / "link")
                names.append("link")
                git(self.tmp, "add", "--", *names)
                out = self.assertBlocked(gate).stdout
                for name in names:
                    self.assertIn(words.format(name), out)

    def test_a_failed_search_reads_every_text_file(self):
        shared = 'case "$*" in *" -- ./"*) {} exit 2 ;; esac\nexec REAL "$@"\n'
        # Every gate searches through one function, so each gate meets the failure that names a
        # wrong file, and one gate each of the others.
        failures = [("cannot start", {"xargs": "exit 127\n"}, self.GATES[:1]),
                    ("exits 2", {"grep": shared.format("")}, self.GATES[:1]),
                    ("names a file, then exits 2",
                     {"grep": shared.format("echo ./clean.txt;")}, self.GATES)]
        for failure, bodies, gates in failures:
            for gate in gates:
                value, words = BLOCKED_VALUES[gate]
                with self.subTest(failure, gate=gate):
                    self.tearDown()
                    self.setUp()
                    self.stage("clean.txt", "Plain notes.\n")
                    self.stage("later.txt", value + "\n")
                    out = self.assertBlocked(gate, PATH=self.shim_path(bodies)).stdout
                    self.assertIn(words.format("later.txt"), out)


class TestSharedSearchPublicHook(SharedSearchCases, GateHarness):
    SEARCHES = 4  # the PII gate also searches for the personal addresses history holds

    def setUp(self):
        super().setUp()
        git(self.tmp, "commit", "-q", "--no-verify", "--allow-empty", "-m", "outside", "--author", f"Ada <{THEIRS}>")


class TestSharedSearchPrivateHook(SharedSearchCases, GateHarness):
    HOOK_FILE = "core/templates/project/pre-commit-private"
    GATES = ("secret", "owner")  # the private hook has no PII gate
    SEARCHES = 2


class TestLinkedWorktree(unittest.TestCase):
    """A commit from a linked worktree runs every gate. Git sets GIT_DIR for a hook there,
    and `git -C .githooks rev-parse --show-toplevel` then answers with the .githooks folder,
    so the secret scan read no file at all."""

    @classmethod
    def setUpClass(cls):
        """One main repo and one linked worktree for the class; each test resets the worktree."""
        cls.tmp = Path(tempfile.mkdtemp(prefix="olivercode-worktree-"))
        cls.main = cls.tmp / "main"
        cls.wt = cls.tmp / "wt"
        scratch_repo(cls.main)
        git(cls.main, "config", "core.hooksPath", ".githooks")
        (cls.main / ".githooks").mkdir()
        shutil.copy2(HOOK, cls.main / ".githooks" / "pre-commit")
        (cls.main / ".githooks" / "pre-commit").chmod(0o755)
        git(cls.main, "add", "-A")
        git(cls.main, "commit", "-q", "--no-verify", "-m", "base")
        git(cls.main, "worktree", "add", "-q", str(cls.wt))
        cls.base = git(cls.main, "rev-parse", "HEAD").stdout.strip()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        git(self.wt, "reset", "-q", "--hard", self.base)
        git(self.wt, "clean", "-fdq")

    def commit_in_worktree(self, rel, body):
        (self.wt / rel).write_text(body, encoding="utf-8")
        git(self.wt, "add", rel)
        return git(self.wt, "commit", "-m", "change", check=False)

    def test_a_secret_blocks(self):
        result = self.commit_in_worktree("config.py", 'KEY = "sk-' + "e" * 32 + '"\n')
        out = result.stdout + result.stderr
        self.assertNotEqual(0, result.returncode, out)
        self.assertIn("secret pattern", out)
