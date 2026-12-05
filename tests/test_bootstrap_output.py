"""What `olivercode bootstrap` leaves in a new repo works: the files it names exist, the
validation passes, the board config is a placeholder, and every shipped workflow is manual.

Each test bootstraps into a scratch repo with HOME and git config isolated, and reaches no network.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from _support import REPO_ROOT, git_env, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, policy  # noqa: E402

LAUNCHER = REPO_ROOT / "scripts" / "olivercode"
BACKLOG_CHECK = REPO_ROOT / "skills" / "backlog" / "scripts" / "check_board_hygiene.py"
WORKFLOWS = REPO_ROOT / "core" / "templates" / "project" / ".github" / "workflows"


def workflow_triggers(text):
    """The keys under the top-level `on:` block of a workflow file."""
    keys, inside = [], False
    for line in text.splitlines():
        if re.match(r"on:\s*$", line):
            inside = True
        elif inside and re.match(r"\S", line) and not line.startswith("#"):
            break
        elif inside:
            m = re.match(r"  ([A-Za-z_]+):", line)
            if m:
                keys.append(m.group(1))
    return keys


class BootstrapOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self, "olivercode-bootout-")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = scratch_repo(self.tmp / "repo")
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", "https://github.com/jane-doe/shop.git"],
                       check=True)
        self.env = git_env(HOME=str(self.home))
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "GATES.md").write_text("# Gates\n")  # a docs gate, so bootstrap ships docs_check
        done = subprocess.run([sys.executable, str(LAUNCHER), "bootstrap", str(self.repo)],
                              env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.out = done.stdout

    def test_a_repo_with_no_versioning_rules_or_docs_gates_gets_neither_script(self):
        bare = scratch_repo(self.tmp / "bare")
        done = subprocess.run([sys.executable, str(LAUNCHER), "bootstrap", str(bare)], env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for name in ("version_cut.py", "docs_check.py"):
            self.assertFalse((bare / "scripts" / name).exists(), name)

    def test_a_stale_copy_of_either_script_is_removed_by_the_next_bootstrap(self):
        names = ("version_cut.py", "docs_check.py")
        for name in names:
            shutil.copy(REPO_ROOT / "core" / "templates" / "project" / "scripts" / name, self.repo / "scripts" / name)
        subprocess.run(["git", "-C", str(self.repo), "add", *(f"scripts/{n}" for n in names)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--no-verify", "-m", "stale copies"], check=True)
        (self.repo / "docs" / "GATES.md").unlink()
        done = subprocess.run([sys.executable, str(LAUNCHER), "bootstrap", str(self.repo)], env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for name in names:
            self.assertFalse((self.repo / "scripts" / name).exists(), name)
        self.assertIn("[REMOVED  ] scripts/docs_check.py", done.stdout)

    def test_every_file_claude_md_names_exists(self):
        self.assertEqual(policy.DEFAULT, json.loads((self.repo / policy.POLICY_FILE).read_text()))
        self.assertIn(f"olivercode backlog-setup {self.repo} --apply", self.out)
        self.assertNotIn("Add this line", self.out)  # the new CLAUDE.md names the command
        self.assertNotIn("public set", self.out)  # the repo has an origin
        claude = (self.repo / "CLAUDE.md").read_text()
        for rel in ("scripts/validate.sh", "docs/backlog-config.json"):
            self.assertIn(rel, claude)
        named = set(re.findall(r"`(?:bash )?((?:scripts|docs)/[A-Za-z0-9_./-]+\.(?:sh|json))`", claude))
        self.assertTrue({"scripts/validate.sh", "docs/backlog-config.json"} <= named)
        self.assertIn("\nBacklog config: `docs/backlog-config.json` names this repo's board.", claude)  # the line a session outside the repo reads (#1752)
        for rel in named:
            self.assertTrue((self.repo / rel).is_file(), rel)
        # No code owner file is written, and no template names an npm script.
        self.assertFalse((self.repo / ".github" / "CODEOWNERS").exists())
        self.assertNotIn("<Repo>", (self.repo / "CLAUDE.md").read_text())
        contract = (self.repo / "docs" / "repo-structure-contract.md").read_text()
        self.assertNotIn("npm run -s qa", contract)
        self.assertNotIn("npm run qa:", contract)

    def validate(self):
        return subprocess.run(["bash", "scripts/validate.sh"], cwd=self.repo, env=self.env, capture_output=True, text=True)

    def test_the_shipped_docs_check_names_a_doc_the_readme_misses_and_validation_passes(self):
        (self.repo / "README.md").write_text("# shop\n")
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("docs/repo-structure-contract.md is not linked from README.md", done.stdout)
        self.assertIn("add a row to its Documentation table", done.stdout)
        self.assertIn("docs check: fix the lines above", done.stdout)

    def test_the_shipped_docs_check_passes_a_repo_with_no_readme(self):
        self.assertFalse((self.repo / "README.md").exists())
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("docs check passed.", done.stdout)

    def test_the_docs_check_step_is_skipped_without_the_docs_check_file(self):
        (self.repo / "scripts" / "docs_check.py").unlink()
        done = self.validate()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertNotIn("=== validate: docs check ===", done.stdout)

    def test_validate_sh_fails_when_the_repo_check_fails(self):
        (self.repo / "package.json").write_text(
            json.dumps({"scripts": {"validate": "exit 1"}}))
        if not shutil.which("npm"):
            self.skipTest("npm is not installed")
        done = subprocess.run(["bash", "scripts/validate.sh"], cwd=self.repo, env=self.env,
                              capture_output=True, text=True)
        self.assertNotEqual(0, done.returncode)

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
        done = subprocess.run([sys.executable, str(LAUNCHER), "bootstrap", str(self.repo)], env=self.env, check=True, capture_output=True, text=True)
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


class ShippedWorkflows(unittest.TestCase):
    def test_every_workflow_triggers_on_workflow_dispatch_only(self):
        files = sorted(WORKFLOWS.glob("*.yml"))
        for path in files:
            self.assertEqual(["workflow_dispatch"], workflow_triggers(path.read_text()), path.name)

    def test_the_manifest_ships_each_workflow(self):
        manifest = json.loads((REPO_ROOT / "shared" / "project-bootstrap-manifest.json").read_text())
        shipped = {Path(e["source"]).name for e in manifest["templatedFiles"]
                   if e["source"].startswith("core/templates/project/.github/workflows/")}
        self.assertEqual({p.name for p in WORKFLOWS.glob("*.yml")}, shipped)


class TestCodeOwnersFile(unittest.TestCase):
    """Bootstrap writes no code owner file, and a repo that holds its own keeps it byte for byte."""

    def setUp(self):
        self.repo = temp_dir(self, "olivercode-offered-")
        scratch_repo(self.repo)

    def bootstrap(self):
        return subprocess.run([sys.executable, str(LAUNCHER), "bootstrap", str(self.repo)], env=git_env(), capture_output=True, text=True)

    def test_a_repo_with_its_own_code_owner_file_keeps_it(self):
        (self.repo / ".github").mkdir()
        owners = b"* @maintainer-team\n"
        (self.repo / ".github" / "CODEOWNERS").write_bytes(owners)
        out = self.bootstrap().stdout
        self.assertEqual(owners, (self.repo / ".github" / "CODEOWNERS").read_bytes())
        # #1802: this repo has no origin
        self.assertIn("The hooks written now are the public set, because the repo has no origin remote.", out)
        self.assertIn(f"add its origin, delete {self.repo / '.githooks' / 'pre-commit'}, then run `olivercode bootstrap ", out)

    def test_an_npm_validation_command_stays_the_repos_command(self):
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"check": "exit 0"}}))
        self.assertEqual(["npm", "run", "check"], agent_loop.validation_command(self.repo))
        done = self.bootstrap()
        self.assertEqual(["npm", "run", "check"], agent_loop.validation_command(self.repo))
        self.assertFalse((self.repo / "scripts" / "validate.sh").exists())
        self.assertIn("scripts/validate.sh is not written, because `npm run check` already validates this repo", done.stdout)
        self.assertIn("Run `npm run check` before every commit.", (self.repo / "CLAUDE.md").read_text())

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_structure_contract_script_passes_in_a_repo_without_github(self):
        self.bootstrap()
        ran = subprocess.run(["node", "scripts/check-structure-contract.mjs"], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)


class BootstrapVariant(unittest.TestCase):
    """The pre-commit variant follows the repo's visibility. A fake gh answers, so no network is reached."""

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
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/jane-doe/shop.git"], check=True)
        env = git_env(HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
        done = subprocess.run([sys.executable, str(LAUNCHER), "bootstrap", str(repo), *flags], env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.calls = (tmp / "calls").read_text().splitlines()
        hook = repo / ".githooks" / "pre-commit"
        return hook.read_bytes() if hook.exists() else None, done.stdout

    def template(self, name):
        return (REPO_ROOT / "core" / "templates" / "project" / name).read_bytes()

    def test_private_repo_gets_the_private_variant(self):
        hook, _ = self.bootstrap("private")
        self.assertEqual(hook, self.template("pre-commit-private"))
        self.assertNotEqual(hook, self.template("pre-commit"))

    def test_public_repo_gets_the_public_variant(self):
        hook, out = self.bootstrap("public")
        self.assertEqual(hook, self.template("pre-commit"))
        self.assertNotIn("private variant written", out)

    def test_unreadable_visibility_gets_the_public_variant_and_says_why(self):
        hook, out = self.bootstrap("")
        self.assertEqual(hook, self.template("pre-commit"))
        self.assertIn("could not read the repo's visibility", out)

    ADVICE = ("Commits, author addresses, issues and comments are visible to anyone.",
              "Commit with your GitHub noreply address, and keep secrets and personal data out.")

    def assert_reads_only(self):
        for call in self.calls:
            self.assertEqual("api", call.split()[0], call)
            self.assertFalse({"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"} & set(call.split()), call)

    def test_a_public_repo_is_shown_its_limit_end_date_and_advice_dry_run_included(self):
        limit = '{"limit": "collaborators_only", "expires_at": "2027-03-04T05:06:07Z"}'
        for flags in ((), ("--dry-run",)):
            _, out = self.bootstrap("public", limit, *flags)
            self.assertIn("Comment limit: collaborators_only, ends on 2027-03-04.", out)
            for line in self.ADVICE:
                self.assertIn(line, out)
            self.assert_reads_only()

    def test_a_public_repo_with_no_limit_is_told_none_is_set(self):
        for flags in ((), ("--dry-run",)):
            _, out = self.bootstrap("public", "{}", *flags)
            self.assertIn("Comment limit: none is set.", out)
            self.assert_reads_only()

    def test_an_unread_limit_is_reported_unchecked_with_the_advice(self):
        _, out = self.bootstrap("public", "")
        self.assertIn("Comment limit: was not checked", out)
        self.assertIn(self.ADVICE[0], out)
        self.assert_reads_only()

    def test_unread_visibility_says_protections_were_not_checked(self):
        _, out = self.bootstrap("")
        self.assertIn("Public repo protections were not checked, because gh could not read the repo's visibility.", out)
        self.assertNotIn("Comment limit", out)
        self.assertNotIn(self.ADVICE[0], out)
        self.assertFalse([c for c in self.calls if "interaction-limits" in c])

    def test_a_private_repo_gets_no_limit_or_public_advice(self):
        for flags in ((), ("--dry-run",)):
            _, out = self.bootstrap("private", "{}", *flags)
            for text in ("Public repo protections", "Comment limit", *self.ADVICE):
                self.assertNotIn(text, out)
            self.assertFalse([c for c in self.calls if "interaction-limits" in c])
