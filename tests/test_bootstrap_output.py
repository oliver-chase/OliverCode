"""What `olivercode bootstrap` leaves in a new repo works: the files it names exist, the
validation passes, and the board config is a placeholder.

Bootstrap runs once per module, into a template repo with an origin. Each BootstrapOutput test works in its
own copy, and every test isolates HOME and git config and reaches no network.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, git, git_env, scratch_repo, temp_dir

from lib import agent_loop, policy  # noqa: E402

LAUNCHER = REPO_ROOT / "scripts" / "olivercode"
BACKLOG_CHECK = REPO_ROOT / "skills" / "backlog" / "scripts" / "check_board_hygiene.py"


def run_bootstrap(repo, env, *flags):
    """Run `olivercode bootstrap` on repo and return the finished process; callers assert the exit code."""
    return subprocess.run([sys.executable, str(LAUNCHER), "bootstrap", str(repo), *flags], env=env, capture_output=True, text=True)


def run_structure_check(repo):
    """Run the structure contract script that bootstrap ships into repo and return the finished process."""
    return subprocess.run(["node", "scripts/check-structure-contract.mjs"], cwd=repo, capture_output=True, text=True)


def setUpModule():
    """One template repo with an origin and a docs gate, bootstrapped once; each BootstrapOutput test copies it."""
    tmp = Path(tempfile.mkdtemp(prefix="olivercode-bootout-template-"))
    unittest.addModuleCleanup(shutil.rmtree, tmp, ignore_errors=True)
    home = tmp / "home"
    home.mkdir()
    repo = scratch_repo(tmp / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/jane-doe/shop.git")
    (repo / "docs").mkdir()
    (repo / "docs" / "GATES.md").write_text("# Gates\n")  # a docs gate, so bootstrap ships docs_check
    done = run_bootstrap(repo, git_env(HOME=str(home)))
    if done.returncode:
        raise RuntimeError(done.stdout + done.stderr)
    BootstrapOutput._template = repo
    BootstrapOutput._template_out = done.stdout


class BootstrapOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self, "olivercode-bootout-")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        shutil.copytree(self._template, self.repo, symlinks=True)
        self.env = git_env(HOME=str(self.home))
        self.out = self._template_out.replace(str(self._template), str(self.repo))

    def test_a_repo_with_no_docs_gates_gets_no_docs_script(self):
        bare = scratch_repo(self.tmp / "bare")
        done = run_bootstrap(bare, self.env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse((bare / "scripts" / "docs_check.py").exists())

    def test_a_stale_copy_of_the_script_is_removed_by_the_next_bootstrap(self):
        shutil.copy(REPO_ROOT / "core" / "templates" / "project" / "scripts" / "docs_check.py", self.repo / "scripts" / "docs_check.py")
        git(self.repo, "add", "scripts/docs_check.py")
        git(self.repo, "commit", "-q", "--no-verify", "-m", "stale copies")
        (self.repo / "docs" / "GATES.md").unlink()
        done = run_bootstrap(self.repo, self.env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse((self.repo / "scripts" / "docs_check.py").exists())
        self.assertIn("[REMOVED  ] scripts/docs_check.py", done.stdout)

    def test_bootstrap_writes_the_default_policy_and_prints_the_next_steps(self):
        self.assertEqual(policy.DEFAULT, json.loads((self.repo / policy.POLICY_FILE).read_text()))
        self.assertIn(f"olivercode backlog-setup {self.repo} --apply", self.out)
        self.assertNotIn("Add this line", self.out)  # the new CLAUDE.md names the command
        self.assertNotIn("public set", self.out)  # the repo has an origin

    def test_every_file_claude_md_names_exists(self):
        claude = (self.repo / "CLAUDE.md").read_text()
        named = set(re.findall(r"`(?:bash )?((?:scripts|docs)/[A-Za-z0-9_./-]+\.(?:sh|json))`", claude))
        self.assertTrue({"scripts/validate.sh", "docs/backlog-config.json"} <= named)
        self.assertIn("\nBacklog config: `docs/backlog-config.json` names this repo's board.", claude)  # the line a session outside the repo reads (#1752)
        for rel in named:
            self.assertTrue((self.repo / rel).is_file(), rel)

    def validate(self):
        return subprocess.run(["bash", "scripts/validate.sh"], cwd=self.repo, env=self.env, capture_output=True, text=True)

    def write_policy(self, **overrides):
        """self.repo's policy.json as policy.DEFAULT with overrides merged in."""
        (self.repo / policy.POLICY_FILE).write_text(json.dumps({**policy.DEFAULT, **overrides}))

    def skip_test_runner(self):
        """Declare self.repo kind "files", so validate passes with no test run, for a test whose subject is not the test runner."""
        self.write_policy(kind="files")

    def test_the_shipped_docs_check_names_a_doc_the_readme_misses_and_validation_passes(self):
        self.skip_test_runner()
        (self.repo / "README.md").write_text("# shop\n")
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("docs/repo-structure-contract.md is not linked from README.md", done.stdout)
        self.assertIn("add a row to its Documentation table", done.stdout)
        self.assertIn("docs check: fix the lines above", done.stdout)

    def test_validate_fails_a_code_repo_with_no_test_runner_and_names_the_gap(self):
        done = self.validate()
        self.assertNotEqual(0, done.returncode)
        self.assertIn("no test runner was found for this repo", done.stdout)
        self.assertIn("This is a gap in OliverCode.", done.stdout)
        self.assertIn("list this repo's test commands under tests.commands in .olivercode/policy.json", done.stdout)
        self.assertIn("File an issue in the OliverCode repo to fix it for good.", done.stdout)

    def test_validate_says_no_tests_ran_for_a_skills_or_files_repo_with_no_test_runner(self):
        for kind in ("skills", "files"):
            with self.subTest(kind=kind):
                self.write_policy(kind=kind)
                done = self.validate()
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertIn("no test runner was found, so no tests ran", done.stdout)

    def test_validate_runs_each_tests_command_and_skips_stack_detection(self):
        (self.repo / "pom.xml").write_text("<project/>\n")  # a stack file present, which tests.commands must skip
        self.write_policy(tests={"commands": ["echo one", "echo two"]})
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("=== validate: bash -c echo one ===", done.stdout)
        self.assertIn("=== validate: bash -c echo two ===", done.stdout)
        self.assertNotIn("mvn", done.stdout)

    def test_validate_fails_when_a_tests_command_fails(self):
        self.write_policy(tests={"commands": ["echo one", "exit 1"]})
        done = self.validate()
        self.assertNotEqual(0, done.returncode)
        self.assertIn("=== validate: bash -c echo one ===", done.stdout)

    def test_the_shipped_docs_check_passes_a_repo_with_no_readme(self):
        self.skip_test_runner()
        self.assertFalse((self.repo / "README.md").exists())
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("docs check passed.", done.stdout)

    def test_the_docs_check_step_is_skipped_without_the_docs_check_file(self):
        self.skip_test_runner()
        (self.repo / "scripts" / "docs_check.py").unlink()
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertNotIn("=== validate: docs check ===", done.stdout)

    def link_launcher(self):
        home = self.home / ".olivercode"
        home.mkdir()
        self.env["OLIVERCODE_HOME"] = str(home)
        (home / "launcher").write_text(str(REPO_ROOT / "scripts" / "olivercode") + "\n")
        return home

    def test_validate_runs_the_stack_the_repo_has_and_fails_when_its_tool_is_missing(self):
        (self.repo / "pom.xml").write_text("<project/>\n")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "mvn").write_text("#!/bin/sh\necho mvn ran\n")
        (bin_dir / "mvn").chmod(0o755)
        done = subprocess.run(["bash", "scripts/validate.sh"], cwd=self.repo, env={**self.env, "PATH": f"{bin_dir}:{self.env['PATH']}"}, capture_output=True, text=True)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("=== validate: mvn -q test ===", done.stdout)

        tool_free_bin = self.tmp / "tool-free-bin"
        tool_free_bin.mkdir()
        for sys_bin_dir in [Path("/usr/bin"), Path("/bin")]:
            if sys_bin_dir.exists():
                for exe in sys_bin_dir.iterdir():
                    if exe.is_file() or exe.is_symlink():
                        if exe.name != "mvn":
                            try:
                                (tool_free_bin / exe.name).symlink_to(exe)
                            except FileExistsError:
                                pass

        missing = subprocess.run(["bash", "scripts/validate.sh"], cwd=self.repo, env={**self.env, "PATH": str(tool_free_bin)}, capture_output=True, text=True)
        self.assertNotEqual(0, missing.returncode)
        self.assertIn("mvn is not installed", missing.stdout)

    def test_a_pass_is_recorded_for_the_tree_and_a_failure_records_nothing(self):
        self.skip_test_runner()
        home = self.link_launcher()
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        rows = [json.loads(line) for line in (home / "validated.jsonl").read_text().splitlines()]
        self.assertEqual([0], [r["exit"] for r in rows])
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"validate": "exit 1"}}))
        if shutil.which("npm"):
            self.assertNotEqual(0, self.validate().returncode)
            self.assertEqual(1, len((home / "validated.jsonl").read_text().splitlines()))

    def test_a_repo_with_skills_runs_the_skill_structure_check(self):
        self.skip_test_runner()
        self.link_launcher()
        (self.repo / "skills" / "greet").mkdir(parents=True)
        (self.repo / "skills" / "greet" / "SKILL.md").write_text("---\nname: greet\ndescription: Say hello.\n---\nSay hello.\n")
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("=== validate: python3 ", done.stdout)
        self.assertIn("check_skill_structure.py", done.stdout)

    def test_the_backlog_config_is_the_placeholder_and_the_skill_rejects_it(self):
        shipped = (self.repo / "docs" / "backlog-config.json").read_text()
        self.assertEqual((REPO_ROOT / "shared" / "backlog-config.example.json").read_text(), shipped)
        done = subprocess.run([sys.executable, str(BACKLOG_CHECK), "--config",
                               str(self.repo / "docs" / "backlog-config.json"), "--verify-config"],
                              env=self.env, capture_output=True, text=True)
        self.assertNotEqual(0, done.returncode, done.stdout)

    def test_files_in_presence_mode_survive_a_second_bootstrap(self):
        mine = {"CLAUDE.md": "MY REPO RULES\n", "docs/backlog-config.json": '{"mine": true}\n', policy.POLICY_FILE: '{"mine": true}\n'}
        for rel, text in mine.items():
            (self.repo / rel).write_text(text)
        done = run_bootstrap(self.repo, self.env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"Add this line to {self.repo / 'CLAUDE.md'}: Run `bash scripts/validate.sh` before every commit.", done.stdout)
        self.assertIn("olivercode backlog-setup", done.stdout)
        for rel, text in mine.items():
            self.assertEqual(text, (self.repo / rel).read_text(), rel)

    def test_the_bootstrapped_repo_gets_the_pre_push_gate(self):
        manifest = json.loads((REPO_ROOT / "shared" / "project-bootstrap-manifest.json").read_text())
        self.assertIn(".githooks/pre-push", [e["target"] for e in manifest["templatedFiles"]])
        hook = self.repo / ".githooks" / "pre-push"
        template = REPO_ROOT / "core" / "templates" / "project" / "pre-push"
        self.assertEqual(template.read_bytes(), hook.read_bytes())
        self.assertTrue(os.access(hook, os.X_OK))
        # With no OliverCode on the path the bootstrapped repo validates, commits and pushes to main.
        self.skip_test_runner()
        remote = scratch_repo(self.tmp / "remote.git", bare=True)
        git(self.repo, "remote", "set-url", "origin", str(remote))
        git(self.repo, "config", "core.hooksPath", ".githooks")
        env = {**self.env, "PATH": "/usr/bin:/bin:/usr/local/bin", "OLIVERCODE_HOME": str(self.home / "none")}
        for name in ("OLIVERCODE_LAUNCHER", "OLIVERCODE_ALLOW_UNVALIDATED_PUSH"):
            env.pop(name, None)
        run = lambda *cmd: subprocess.run(cmd, cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(0, run("bash", "scripts/validate.sh").returncode)
        run("git", "add", "-A")
        commit = run("git", "commit", "-q", "-m", "Bootstrap (#1)")
        self.assertEqual(0, commit.returncode, commit.stdout + commit.stderr)
        pushed = run("git", "push", "origin", "HEAD:main")
        self.assertEqual(0, pushed.returncode, pushed.stdout + pushed.stderr)
        self.assertIn("Gate 5 passed (scripts/validate.sh, no olivercode)", pushed.stdout + pushed.stderr)


class TestBootstrapWithoutOrigin(unittest.TestCase):
    """Bootstrap into a repo with no origin: a repo's own code owner file is kept byte for byte, an npm validation
    command stays the repo's, and the structure contract script passes without GitHub."""

    def setUp(self):
        self.repo = temp_dir(self, "olivercode-offered-")
        scratch_repo(self.repo)

    def test_a_repo_with_its_own_code_owner_file_keeps_it(self):
        (self.repo / ".github").mkdir()
        owners = b"* @maintainer-team\n"
        (self.repo / ".github" / "CODEOWNERS").write_bytes(owners)
        out = run_bootstrap(self.repo, git_env()).stdout
        self.assertEqual(owners, (self.repo / ".github" / "CODEOWNERS").read_bytes())
        # #1802: this repo has no origin
        self.assertIn("The hooks written now are the public set, because the repo has no origin remote.", out)
        self.assertIn(f"add its origin, delete {self.repo / '.githooks' / 'pre-commit'}, then run `olivercode bootstrap ", out)

    def test_an_npm_validation_command_stays_the_repos_command(self):
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"check": "exit 0"}}))
        done = run_bootstrap(self.repo, git_env())
        self.assertEqual(["npm", "run", "check"], agent_loop.validation_command(self.repo))
        self.assertFalse((self.repo / "scripts" / "validate.sh").exists())
        self.assertIn("scripts/validate.sh is not written, because `npm run check` already validates this repo", done.stdout)
        self.assertIn("Run `npm run check` before every commit.", (self.repo / "CLAUDE.md").read_text())

    def test_a_declared_kind_only_falls_back_when_the_repo_names_no_command_of_its_own(self):  # #2948
        (self.repo / ".olivercode").mkdir()
        (self.repo / ".olivercode" / "policy.json").write_text(json.dumps({"kind": "skills"}))
        self.assertIsNone(agent_loop.validation_command(self.repo))  # no skills folder, no .githooks/pre-commit: nothing to run
        (self.repo / "skills" / "a").mkdir(parents=True)
        (self.repo / "skills" / "a" / "SKILL.md").write_text("---\nname: a\ndescription: x\n---\n")
        fallback = agent_loop.validation_command(self.repo)
        self.assertEqual([sys.executable], fallback[:1])
        self.assertIn("check_skill_structure.py", fallback[1])
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"check": "exit 0"}}))
        (self.repo / "CLAUDE.md").write_text("Run `npm run check` before every commit.\n")
        self.assertEqual(["npm", "run", "check"], agent_loop.validation_command(self.repo))  # the repo's own command wins
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / "scripts" / "validate.sh").write_text("#!/usr/bin/env bash\nexit 0\n")
        self.assertEqual(["bash", "scripts/validate.sh"], agent_loop.validation_command(self.repo))

    def test_the_structure_contract_script_fails_a_package_script_git_does_not_track(self):
        run_bootstrap(self.repo, git_env())
        (self.repo / "scripts" / "x.sh").write_text("echo x\n")
        (self.repo / "scripts" / "x.ts").write_text("console.log('x')\n")
        (self.repo / "package.json").write_text('{"scripts": {"a": "bash scripts/x.sh", "b": "tsx scripts/x.ts"}}')

        def check(code):
            ran = run_structure_check(self.repo)
            self.assertEqual(code, ran.returncode, ran.stdout + ran.stderr)
            return ran

        self.assertIn("not git-tracked", check(1).stderr)
        self.assertIn("scripts/x.ts", check(1).stderr)
        git(self.repo, "add", "scripts/x.sh", "scripts/x.ts")
        check(0)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_structure_contract_script_passes_in_a_repo_without_github(self):
        run_bootstrap(self.repo, git_env())
        ran = run_structure_check(self.repo)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)


class BootstrapVariant(unittest.TestCase):
    """The pre-commit variant follows the repo's tag, so visibility alone never drops the PII scan. A fake gh answers, so no network is reached."""

    def bootstrap(self, answer, limit="{}", *flags):
        """Run bootstrap with a gh that answers the visibility and the comment limit. An empty answer is a failed read."""
        tmp = temp_dir(self, "olivercode-bootvar-")
        home = tmp / "home"
        home.mkdir()
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        reply = lambda text: f"echo '{text}'" if text else "exit 1"
        gh.write_text(f'#!/bin/sh\necho "$@" >> "{tmp}/calls"\ncase "$2" in\n*/interaction-limits) {reply(limit)} ;;\n*) {reply(answer)} ;;\nesac\n')
        gh.chmod(0o755)
        repo = scratch_repo(tmp / "repo")
        git(repo, "remote", "add", "origin", "https://github.com/jane-doe/shop.git")
        env = git_env(HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
        done = run_bootstrap(repo, env, *flags)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.calls = (tmp / "calls").read_text().splitlines()
        hook = repo / ".githooks" / "pre-commit"
        return hook.read_bytes() if hook.exists() else None, done.stdout

    def template(self, name):
        return (REPO_ROOT / "core" / "templates" / "project" / name).read_bytes()

    def test_an_untagged_repo_gets_the_pii_scan_whatever_its_visibility(self):
        self.assertNotEqual(self.template("pre-commit-private"), self.template("pre-commit"))
        rows = (
            # gh's visibility answer, the hook variant it gets, text that must appear, text that must not
            ("private", "pre-commit", (), ()),
            ("public", "pre-commit", (), ("The hook without the PII scan applies",)),
            ("", "pre-commit", ("Public repo protections were not checked, because gh could not read the repo's visibility.",),
             ("Comment limit", self.ADVICE[0])),
        )
        for answer, variant, appears, absent in rows:
            with self.subTest(answer=answer):
                hook, out = self.bootstrap(answer)
                self.assertEqual(hook, self.template(variant))
                for text in appears:
                    self.assertIn(text, out)
                for text in absent:
                    self.assertNotIn(text, out)
                if answer != "public":
                    self.assertFalse([c for c in self.calls if "interaction-limits" in c])
                self.assert_reads_only()

    ADVICE = ("Commits, author addresses, issues and comments are visible to anyone.",
              "Commit with your GitHub noreply address, and keep secrets and personal data out.")

    def assert_reads_only(self):
        for call in self.calls:
            self.assertEqual("api", call.split()[0], call)
            self.assertFalse({"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"} & set(call.split()), call)

    def test_a_public_repos_comment_limit_is_shown_none_or_unchecked_with_the_advice(self):
        rows = (
            # the limit gh answers, text that must appear
            ('{"limit": "collaborators_only", "expires_at": "2027-03-04T05:06:07Z"}',
             ("Comment limit: collaborators_only, ends on 2027-03-04.", *self.ADVICE)),
            ("{}", ("Comment limit: none is set.",)),
            ("", ("Comment limit: was not checked", self.ADVICE[0])),
        )
        for limit, appears in rows:
            for flags in ((), ("--dry-run",)):
                with self.subTest(limit=limit, flags=flags):
                    _, out = self.bootstrap("public", limit, *flags)
                    for text in appears:
                        self.assertIn(text, out)
                    self.assert_reads_only()

    def test_a_private_repo_gets_no_limit_or_public_advice(self):
        _, out = self.bootstrap("private", "{}", "--dry-run")
        for text in ("Public repo protections", "Comment limit", *self.ADVICE):
            self.assertNotIn(text, out)
        self.assertFalse([c for c in self.calls if "interaction-limits" in c])
