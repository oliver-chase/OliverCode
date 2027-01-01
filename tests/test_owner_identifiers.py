"""The owner-identifier gate (#79), run against each shipped pre-commit hook. Its merge exemption is tested for both the owner-identifier and the PII gate; the PII gate's other cases are in test_precommit_gates.py.

Offline: scratch repos from _support. The author name is built at runtime, so no real name
appears in this file.
"""

import json
import os
import shutil
from pathlib import Path

from _support import git
from test_precommit_gates import GateHarness, setUpModule, tearDownModule  # noqa: F401
__all__ = ["setUpModule", "tearDownModule"]  # unittest runs them from this module

CONFIG = "docs/IDENTIFIER-GATE.json"
FAKE = "zorbian" + "quill"  # a made-up one-word name, joined at runtime


def gate_config(**fields):
    return json.dumps({"configGlobs": [], "localData": [], **fields}, indent=2) + "\n"


NAME = f"{FAKE.capitalize()} Vantrel"
SHOP = gate_config(configGlobs=["shop/*.json"])


def row(staged, blocks=(), user=(), author=None, remote=None, committed=None, absent=()):
    """One hook run: who committed (`user` sets the git identity, `author` adds a commit by someone
    else), the origin, files committed first, files staged, and the `file:line` the gate must name
    (none means it passes).
    A staged file that no entry of `blocks` names must not be named."""
    return dict(staged=staged, blocks=blocks, user=user, author=author, remote=remote, committed=committed or {}, absent=absent)


# Cases that share an identity, origin and committed files are staged together, one file each.
TABLE = [
    # The full name and an email local part count, a single name word does not, and matching is on whole words in any case.
    # The built-in local folders and the gate's own config pass.
    row({"skills/demo/SKILL.md": f"intro\nowned by {FAKE.capitalize()} today\n",
         "docs/guide.md": f"{FAKE}\n", "tests/test_x.py": f"# {FAKE}\n",
         "full.txt": f"{NAME} wrote this\n", "word.txt": "Vantrel wrote this\n",
         "other.txt": f"{FAKE}ish and un{FAKE} are other words\n", "caps.txt": FAKE.upper() + "\n",
         "scratch/n.txt": f"{FAKE}\n", ".secrets/k.txt": f"{FAKE}\n",
         "docs/backlog-config.json": f"{FAKE}\n",
         CONFIG: gate_config(localDataReasons={FAKE: "the owner"})},
        ["skills/demo/SKILL.md:2", "docs/guide.md:1", "tests/test_x.py:1", "full.txt:1",
         "caps.txt:1"], absent=[FAKE]),
    row({f"docs/who{n}.md": prose + "\n" for n, prose in enumerate(
            ("by Zorbquill Kesh-Vantrel.", "by Zorbquill Kesh Vantrel",
             "by zorbquill kesh’vantrel"))},
        [f"docs/who{n}.md:1" for n in range(3)],
        user=["Zorbquill Kesh-Vantrel <anon@example.invalid>"]),
    row({"docs/who.md": "written by José García Vantrel\n"}, ["docs/who.md:1"],
        user=["José García-Vantrel <anon@example.invalid>"]),
    row({"b.txt": "quillomarr\n"}, ["b.txt:1"], author="Ola Pen <quillomarr@example.invalid>"),
    # A byte that is not UTF-8 beside the name does not hide it, and the file is named.
    row({"latin.txt": b"caf\xe9 " + f"{NAME} wrote this\n".encode()}, ["latin.txt:1"]),
    # A NUL byte, which marks a file binary, hides an owner's name no better than an odd byte does.
    row({"nul.bin": b"before\x00" + f"{NAME} wrote this".encode() + b"\x00after"}, ["nul.bin:1"]),
    # The remote owner counts, and the project may name its own remote path, package and spaced repo name.
    row({"a.txt": "see acme-widgets here\n"}, ["a.txt:1"], remote="git@github.com:acme-widgets/repo.git"),
    row({"package.json": '{"name": "@acme-widgets/widget-core"}\n',
         "README.md": "npm i github:acme-widgets/widget-lib and import @acme-widgets/widget-core\n",
         "staff.md": "github:acme-widgets/widget-lib is maintained by acme-widgets staff\n"},
        ["staff.md:1"],
        remote="https://github.com/acme-widgets/widget-lib.git"),
    row({"README.md": "The widget library docs live here.\n",
         "ask.md": "Ask acme-widgets about the widget library.\n"},
        ["ask.md:1"], author="Widget Library <wl@example.invalid>",
        remote="https://github.com/acme-widgets/widget-library.git"),
    row({"docs/who.md": f"by {NAME}\n"}, ["docs/who.md:1"], remote=f"https://github.com/{FAKE}/{FAKE}.git"),
    # An author name of ordinary words blocks only the phrase.
    row({"a.txt": "Each person reads the scratch file.\n",
         "b.txt": "Written by Scratch Person.\n"}, ["b.txt:1"],
        author="Scratch Person <sp@example.invalid>"),
    # A committed local-data glob passes its files; a file outside still blocks.
    row({"fixtures/data.json": f'{{"who": "{FAKE}"}}\n', "src/app.py": f"# {FAKE}\n"},
        ["src/app.py:1"],
        committed={CONFIG: gate_config(localData=["fixtures/*"])}),
    # Account keys in a config glob count; numeric, hex and role values and a regex character do not switch anything off.
    row({"alpha.txt": "welcome to alphawidgets\n", "prints.txt": "welcome to acme prints\n",
         "plain.txt": "the word plainvalue is fine\n",
         "name.txt": f"by {NAME}\n", "colors.txt": "colors #00ff88 id 1234567 write to support\n"},
        ["alpha.txt:1", "prints.txt:1", "name.txt:1"],
        committed={CONFIG: SHOP,
                   "shop/a.json": '{"accountName": "alphawidgets", "shopName": "betastore"}\n',
                   "shop/b.json": '{"shopName": "Acme Prints", "other": "plainvalue"}\n',
                   "shop/c.json": '{"shopName": "Studio (Etsy"}\n',
                   "shop/d.json": '{"brandColor": "#00ff88", "shopId": "1234567", '
                                  '"ownerMail": "support"}\n'}),
    row({"README.txt": "by ace2024\n"}, ["README.txt:1"], user=["Ace2024 Vantrel <anon@example.invalid>"],
        committed={CONFIG: SHOP, "shop/config.json": '{"shopName": "ace2024"}\n'}),
    # Generic and Anthropic session authors add no words (#133).
    row({"a.txt": "Claude dependabot github anthropic noreply\n",
         "b.txt": "A session tracker. Run olivercode conform here.\n"},
        user=["Claude <noreply@anthropic.com>",
              "dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>",
              "claude-session <noreply@anthropic.com>"]),
]


class IdentifierSetup:
    def setUp(self):
        super().setUp()
        git(self.tmp, "config", "user.name", NAME)
        git(self.tmp, "config", "user.email", f"{FAKE}@example.invalid")
        self.stage("seed.txt", "seed\n")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "seed")


class TestIdentifiersOliverCodeHook(IdentifierSetup, GateHarness):
    """Every rule of the gate, run against OliverCode's own hook. The two templates are built from the same gate
    source by build-hooks.py, so the private one gets one wiring test."""

    HOOK_FILE = ".githooks/pre-commit"

    def test_each_identifier_case_gets_its_verdict(self):
        for case in TABLE:
            with self.subTest(staged=sorted(case["staged"]), user=case["user"], author=case["author"], remote=case["remote"]):
                self.tearDown()
                self.setUp()
                for n, who in enumerate(case["user"]):
                    name, email = who[:-1].split(" <")
                    git(self.tmp, "config", "user.name", name)
                    git(self.tmp, "config", "user.email", email)
                    git(self.tmp, "commit", "-q", "--no-verify", "--allow-empty", "-m", f"author {n}")
                if case["author"]:
                    git(self.tmp, "commit", "-q", "--no-verify", "--allow-empty", "-m", "other author", "--author", case["author"])
                if case["remote"]:
                    git(self.tmp, "remote", "add", "origin", case["remote"])
                for rel, body in case["committed"].items():
                    self.stage(rel, body)
                if case["committed"]:
                    git(self.tmp, "commit", "-q", "--no-verify", "-m", "config")
                for rel, body in case["staged"].items():
                    self.stage(rel, body)
                out = (self.assertBlocked("owner identifier") if case["blocks"] else self.assertAllowed()).stdout
                for word in case["blocks"]:
                    self.assertIn(f"  {word} names the owner", out)
                for rel in case["staged"]:
                    if not any(word.startswith(f"{rel}:") for word in case["blocks"]):
                        self.assertNotIn(f"  {rel}:", out)
                for word in case["absent"]:
                    self.assertNotIn(word, out.lower())

    @staticmethod
    def link_olivercode(bin_dir):
        (bin_dir / "olivercode").unlink(missing_ok=True)
        (bin_dir / "olivercode").symlink_to(Path(__file__).resolve().parent.parent / "scripts" / "olivercode")

    def stub_gh(self, body):
        """A gh on PATH that logs each call to gh.log, then runs `body`."""
        bin_dir = self.tmp.parent / (self.tmp.name + "-bin")
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / "gh"
        stub.write_text(f'#!/bin/sh\necho "$@" >> "{bin_dir}/gh.log"\n{body}\n')
        stub.chmod(0o755)
        self.link_olivercode(bin_dir)
        self.addCleanup(shutil.rmtree, bin_dir, True)
        return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "OLIVERCODE_HOME": str(bin_dir / "home")}, bin_dir / "gh.log"

    def test_the_owner_type_is_asked_once_and_a_failed_lookup_keeps_the_personal_rule(self):
        git(self.tmp, "remote", "add", "origin", "https://github.com/acme-widgets/repo.git")
        env, log = self.stub_gh("echo Organization")
        self.stage("a.txt", "plain\n")
        self.assertAllowed(**env)
        self.assertAllowed(**env)
        self.assertEqual(len(log.read_text().splitlines()), 1)
        # An org owner passes where a failed lookup blocks the same file.
        self.stage("a.txt", "by acme-widgets\n")
        self.assertAllowed(**env)
        (self.tmp / ".git" / "oc-owner-type").unlink()
        env, log = self.stub_gh("exit 1")
        self.assertIn("a.txt:1", self.assertBlocked("owner identifier", **env).stdout)
        self.assertFalse((self.tmp / ".git" / "oc-owner-type").exists())

    def never_ship_env(self, terms):
        """The environment where `olivercode` is on the PATH and the local config lists TERMS under neverShip."""
        bin_dir = self.tmp.parent / (self.tmp.name + "-oc")
        bin_dir.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, bin_dir, True)
        self.link_olivercode(bin_dir)
        config = bin_dir / "local.json"
        config.write_text(json.dumps({"neverShip": terms}))
        return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "OLIVERCODE_LOCAL_CONFIG": str(config)}

    def test_a_never_ship_term_blocks_in_any_spelling_and_names_no_term(self):
        for terms, line in ((["Example Co"], "by Example-Co\n"), (["Example Co"], "EXAMPLE CO\n"), (["Ab Co"], "see abco\n")):
            with self.subTest(terms=terms, line=line):
                self.stage("a.txt", line)
                out = self.assertBlocked("never ship", **self.never_ship_env(terms)).stdout
                self.assertIn("  a.txt:1 names the owner", out)
                self.assertNotIn("example", out.lower().replace("example.invalid", ""))
                self.assertNotIn("abco", out.lower())

    def test_a_tree_scan_finds_a_committed_never_ship_term(self):
        self.stage("a.txt", "Example Co\n")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "term")
        self.stage("b.txt", "clean\n")
        env = self.never_ship_env(["Example Co"])
        self.assertAllowed(**env)
        self.assertIn("  a.txt:1 names the owner", self.assertBlocked("tree", OLIVERCODE_SCAN_TREE="1", **env).stdout)

    def test_with_no_list_the_gate_says_it_read_none_and_passes(self):
        self.stage("a.txt", "abco\n")
        self.assertIn("neverShip list was not read", self.assertAllowed(**self.never_ship_env([])).stdout)
        self.assertIn("neverShip list was not read", self.assertAllowed(OLIVERCODE_LAUNCHER="", HOME=str(self.tmp), PATH=self.path_without("olivercode")).stdout)

    def test_a_never_ship_term_blocks_when_olivercode_is_not_on_the_path(self):
        env = self.never_ship_env(["Example Co"])
        launcher = Path(env["PATH"].split(":")[0]) / "olivercode"
        env["PATH"] = self.path_without("olivercode")
        self.stage("a.txt", "by Example-Co\n")
        self.assertBlocked("never ship", OLIVERCODE_LAUNCHER=str(launcher), **env)

    def test_a_missing_python_blocks_because_the_scan_could_not_run(self):
        self.stage("a.txt", "plain\n")
        result = self.assertBlocked("owner identifier", PATH=self.path_without("python"))
        self.assertIn("python3 is needed", result.stdout)

    def test_nothing_derivable_skips_with_a_note(self):
        shutil.rmtree(self.tmp / ".git" / "refs" / "heads", ignore_errors=True)
        (self.tmp / ".git" / "refs" / "heads").mkdir()
        (self.tmp / ".git" / "packed-refs").unlink(missing_ok=True)
        self.stage("a.txt", f"{FAKE}\n")
        self.assertIn("skipped", self.assertAllowed(**self.never_ship_env([])).stdout)


# A merge of origin's default branch passes a file that branch already lists, and any other merge reads HEAD's lists alone.
MERGED = {
    "owner": ("LICENSE", f"{NAME} wrote this\n", CONFIG, "localData", "  LICENSE:1 names the owner"),
    "pii": ("NOTES.txt", "/Users/" + "jdoe/x\n", "docs/PII-GATE.json", "exempt", "BLOCKED: NOTES.txt contains PII"),
}


class TestMergedExemption(IdentifierSetup, GateHarness):
    HOOK_FILE = ".githooks/pre-commit"

    def merge_in_progress(self, gate, case):
        """The story branch predates the default branch, which added the file and its exemption; CASE bends the merge."""
        name, body, config, key, _ = MERGED[gate]
        git(self.tmp, "checkout", "-q", "-b", "default")
        self.stage(name, body)
        listed = [name, "story.txt"]
        self.stage(config, json.dumps({"configGlobs": [], "localData": [], "exempt": [], key: listed}))
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "default adds the file")
        merged = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
        if case == "withdrawn":
            self.stage(config, json.dumps({"configGlobs": [], "localData": [], "exempt": []}))
            git(self.tmp, "commit", "-q", "--no-verify", "-m", "default withdraws it")
        tip = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
        git(self.tmp, "checkout", "-q", "-b", "story", "HEAD~" + ("2" if case == "withdrawn" else "1"))
        self.stage("story.txt", "own\n")
        git(self.tmp, "commit", "-q", "--no-verify", "-m", "story work")
        parents = [merged]
        if case == "two":
            git(self.tmp, "checkout", "-q", "-b", "other", "HEAD~1")
            self.stage("b.txt", "b\n")
            git(self.tmp, "commit", "-q", "--no-verify", "-m", "other")
            other = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
            git(self.tmp, "checkout", "-q", "story")
            parents.append(other)
            tip = git(self.tmp, "commit-tree", f"{merged}^{{tree}}", "-p", merged, "-p", other, "-m", "both").stdout.strip()
        git(self.tmp, "update-ref", "refs/remotes/origin/default", tip)
        if case == "unpushed":
            git(self.tmp, "update-ref", "refs/remotes/origin/default", "HEAD~1")
        if case != "no_default":
            git(self.tmp, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/default")
        git(self.tmp, "merge", "-q", "--no-commit", "--no-ff", *parents)
        if case == "edited":
            self.stage(name, body + "more\n")
        elif case == "mode":
            git(self.tmp, "update-index", "--chmod=+x", name)
        elif case == "own":
            self.stage("story.txt", body)

    def test_each_merge_gets_its_verdict(self):
        cases = ("passes", "edited", "mode", "own", "unpushed", "two", "withdrawn", "no_default")
        for gate, case in [(g, c) for g in MERGED for c in cases]:
            with self.subTest(gate=gate, case=case):
                self.tearDown()
                self.setUp()
                self.merge_in_progress(gate, case)
                if case == "passes":
                    self.assertAllowed()
                else:
                    self.assertIn(MERGED[gate][4] if case != "own" else "story.txt", self.assertBlocked(case).stdout)


class TestIdentifiersPrivateTemplateHook(IdentifierSetup, GateHarness):
    HOOK_FILE = "core/templates/project/pre-commit-private"

    def test_a_derived_author_name_blocks(self):
        self.stage("skills/demo/SKILL.md", f"owned by {FAKE.capitalize()} today\n")
        self.assertIn("skills/demo/SKILL.md:1", self.assertBlocked("owner identifier").stdout)
