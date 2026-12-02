"""Direct tests for the launcher commands that had none: sync-hooks, bootstrap, and sync-hooks' commit step.

Every test runs against a scratch checkout and a scratch HOME. Nothing reaches the network, and
git reads no machine config (tests/_support.py).
"""

import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

from _fleet_case import ScratchHome
from _support import REPO_ROOT, git, git_env, load_script, scratch_repo, quiet

TEMPLATES = REPO_ROOT / "core" / "templates" / "project"
RUNNER = REPO_ROOT / "scripts" / "lib" / "smoke_runner.py"
VALIDATE_HEAD = (b"#!/usr/bin/env bash\nset -euo pipefail\n\nREPO_ROOT=\"$(cd \"$(dirname \"${BASH_SOURCE[0]}\")/..\" && pwd)\"\ncd \"$REPO_ROOT\"\n\n")
VALIDATE_TAIL = b"# bash runs the hook whether or not its executable bit survived a copy.\nif [[ -f .githooks/pre-commit ]]; then\n  bash .githooks/pre-commit\nfi\n"
# The block an older release wrote into validate.sh (#1315), byte for byte.
QUEUE_BLOCK = (b"# managed:validate-queue block\n"
               b"if [[ -z \"${VALIDATE_QUEUE_SLOT:-}\" ]]; then\n"
               b"  if [[ -x \"$VALIDATE_QUEUE_BIN\" ]]; then\n"
               b"    VALIDATE_QUEUE_SLOT=none\n"
               b"  else\n"
               b"    echo \"running unqueued\" >&2\n"
               b"  fi\n"
               b"fi\n"
               b"\n")
VALIDATE_WITHOUT_BLOCK = VALIDATE_HEAD + VALIDATE_TAIL
VALIDATE_WITH_BLOCK = VALIDATE_HEAD + QUEUE_BLOCK + VALIDATE_TAIL
launcher = load_script("scripts/olivercode", "olivercode_launcher")
from lib import cmd_fleet, gitfiles, local_config  # noqa: E402  (load_script put scripts/ on the path)


class TestCommandSyncHooks(ScratchHome):
    def setUp(self):
        super().setUp()
        (self.oc / "core" / "templates").mkdir(parents=True)
        shutil.copytree(TEMPLATES, self.oc / "core" / "templates" / "project")
        self.fleet = self.tmp / "fleet"
        self.fleet.mkdir()
        self.private = {}

    def sync(self, private=None, repo=None):
        with mock.patch.object(cmd_fleet, "_private_repos", return_value=private if private is not None else self.private):
            return quiet(launcher.command_sync_hooks, self.oc, repo=repo)

    def test_a_private_repo_gets_the_private_variant_as_its_live_hook_and_a_hooks_path(self):
        repo = scratch_repo(self.tmp / "vault")
        (repo / ".githooks").mkdir()
        shutil.copy(TEMPLATES / "pre-commit-private", repo / ".githooks" / "pre-commit-private")  # a leftover copy that holds no other check
        code, out = self.sync({"vault": repo})
        self.assertEqual(code, 0)
        self.assertIn("[OK] vault: private-variant hook synced", out)
        self.assertEqual(["commit-msg", "pre-commit", "pre-push"], sorted(p.name for p in (repo / ".githooks").iterdir()))
        self.assertEqual((repo / ".githooks" / "pre-commit").read_bytes(), (TEMPLATES / "pre-commit-private").read_bytes())
        self.assertTrue(os.access(repo / ".githooks" / "pre-commit", os.X_OK))
        self.assertEqual(git(repo, "config", "--get", "core.hooksPath").stdout.strip(), ".githooks")
        self.assertFalse((repo / ".githooks" / "pre-commit-private").exists())

    def test_a_private_repo_outside_repo_root_is_synced_with_the_private_variant(self):
        repo = scratch_repo(self.tmp / "elsewhere" / "notes")
        _, out = self.sync({"notes": repo})
        self.assertIn("[OK] notes", out)
        self.assertEqual((repo / ".githooks" / "pre-commit").read_bytes(),
                         (TEMPLATES / "pre-commit-private").read_bytes())

    def test_a_private_repo_with_no_git_folder_is_skipped(self):
        _, out = self.sync({"notes": self.tmp / "nowhere"})
        self.assertIn("[SKIP] notes: no .git", out)

    def test_a_named_path_sync_does_not_reach_is_left_alone_and_the_output_says_why(self):
        listed = scratch_repo(self.tmp / "vault")
        stranger = scratch_repo(self.tmp / "stranger")
        code, out = self.sync({"vault": listed}, repo=str(stranger))
        self.assertEqual(1, code)
        self.assertIn(f"[SKIP] {stranger}: sync-hooks reaches only privateRepos entries and checkouts under repoRoot", out)
        self.assertFalse((stranger / ".githooks").exists())
        self.assertFalse((listed / ".githooks").exists())

    def test_with_the_harness_config_it_touches_nothing_outside_the_temp_dir(self):
        """No fixture config: the machine's olivercode.local.json must not reach the run."""
        self.assertEqual([], os.listdir(local_config.load_local()["repoRoot"]))
        self.assertEqual({}, cmd_fleet._private_repos())
        scratch_repo(self.fleet / "alpha")
        code, out = quiet(launcher.command_sync_hooks, self.oc)
        self.assertEqual(code, 0)
        self.assertIn("0 target(s) synced, 0 skipped.", out)
        self.assertFalse((self.fleet / "alpha" / ".githooks").exists())

    def test_a_second_run_changes_nothing(self):
        repo = scratch_repo(self.fleet / "alpha")
        self.sync({"alpha": repo})
        first = (repo / ".githooks" / "pre-commit").read_bytes()
        code, _ = self.sync({"alpha": repo})
        self.assertEqual(code, 0)
        self.assertEqual((repo / ".githooks" / "pre-commit").read_bytes(), first)

    def test_the_queue_block_is_removed_and_nothing_else_in_validate_sh_changes(self):
        repo = scratch_repo(self.fleet / "alpha")
        (repo / "scripts").mkdir()
        (repo / "scripts" / "validate.sh").write_bytes(VALIDATE_WITH_BLOCK)
        (repo / "scripts" / "validate.sh").chmod(0o755)
        code, out = self.sync({"alpha": repo})
        self.assertEqual(code, 0, out)
        self.assertEqual(VALIDATE_WITHOUT_BLOCK, (repo / "scripts" / "validate.sh").read_bytes())
        self.assertTrue(os.access(repo / "scripts" / "validate.sh", os.X_OK))
        self.assertNotIn(b"queue", (repo / "scripts" / "validate.sh").read_bytes())

    def test_a_validate_sh_with_no_block_is_left_as_it_is(self):
        repo = scratch_repo(self.fleet / "alpha")
        (repo / "scripts").mkdir()
        (repo / "scripts" / "validate.sh").write_bytes(VALIDATE_WITHOUT_BLOCK)
        self.sync({"alpha": repo})
        self.assertEqual(VALIDATE_WITHOUT_BLOCK, (repo / "scripts" / "validate.sh").read_bytes())

    def test_a_block_with_no_closing_fi_is_left_alone(self):
        self.assertIsNone(cmd_fleet._without_queue_block(b"# managed:validate-queue block\nif x; then\n  echo\n"))


class CommitCase(ScratchHome):
    """One private repo named alpha, and a sync of it that commits unless told otherwise."""

    def setUp(self):
        super().setUp()
        (self.oc / "core" / "templates").mkdir(parents=True)
        shutil.copytree(TEMPLATES, self.oc / "core" / "templates" / "project")
        self.fleet = self.tmp / "fleet"
        self.fleet.mkdir()
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp / "ochome")})
        env.start()
        self.addCleanup(env.stop)

    def repo(self, name="alpha"):
        repo = scratch_repo(self.fleet / name)
        (repo / "README").write_text("hello\n")
        git(repo, "add", "README")
        git(repo, "commit", "-q", "--no-verify", "-m", "First commit")
        return repo

    def sync(self, *, commit=True, story="acme/widgets#7", archived=None, private=None, repo=None):
        with mock.patch.object(cmd_fleet, "_private_repos", return_value=private or {"alpha": self.fleet / "alpha"}), \
                mock.patch.object(cmd_fleet._repo_state, "archived", return_value=archived), \
                mock.patch.dict(os.environ, git_env(), clear=True):
            return quiet(launcher.command_sync_hooks, self.oc, commit=commit, story=story, repo=repo)


class TestSyncHooksCommit(CommitCase):
    """`sync-hooks --commit`: the hook files sync wrote are committed by path, and only those."""

    def test_a_changed_hook_is_committed_by_path_and_an_unrelated_staged_file_stays_staged(self):
        repo = self.repo()
        (repo / "other.txt").write_text("staged for another reason\n")
        git(repo, "add", "other.txt")
        code, out = self.sync()
        self.assertEqual(0, code, out)
        self.assertRegex(out, r"alpha: committed [0-9a-f]{7,}")
        self.assertEqual("A  other.txt", git(repo, "status", "--porcelain").stdout.strip())
        self.assertEqual({".githooks/commit-msg", ".githooks/pre-commit", ".githooks/pre-push"},
                         set(git(repo, "show", "--name-only", "--format=", "HEAD").stdout.split()))
        message = git(repo, "log", "-1", "--format=%B").stdout
        self.assertTrue(message.startswith("Sync the managed hook files from OliverCode (acme/widgets#7)\n"))
        self.assertIn("\nNo test: managed hook files copied from OliverCode\n", message)
        self.assertEqual("Size: XS", message.strip().splitlines()[-1])

    def test_the_queue_block_removal_is_committed_by_path(self):
        repo = self.repo()
        (repo / "scripts").mkdir()
        (repo / "scripts" / "validate.sh").write_bytes(VALIDATE_WITH_BLOCK)
        git(repo, "add", "scripts/validate.sh")
        git(repo, "commit", "-q", "--no-verify", "-m", "Add validate")
        code, out = self.sync()
        self.assertEqual(0, code, out)
        self.assertIn("scripts/validate.sh", git(repo, "show", "--name-only", "--format=", "HEAD").stdout.split())
        self.assertEqual(VALIDATE_WITHOUT_BLOCK, git(repo, "show", "HEAD:scripts/validate.sh").stdout.encode())
        self.assertEqual("", git(repo, "status", "--porcelain").stdout.strip())

    def test_an_uncommitted_validate_sh_without_the_block_is_not_committed(self):
        repo = self.repo()
        (repo / "scripts").mkdir()
        (repo / "scripts" / "validate.sh").write_bytes(VALIDATE_WITHOUT_BLOCK)
        git(repo, "add", "scripts/validate.sh")
        git(repo, "commit", "-q", "--no-verify", "-m", "Add validate")
        (repo / "scripts" / "validate.sh").write_bytes(VALIDATE_WITHOUT_BLOCK + b"echo the owner's own edit\n")
        code, out = self.sync()
        self.assertEqual(0, code, out)
        self.assertNotIn("scripts/validate.sh", git(repo, "show", "--name-only", "--format=", "HEAD").stdout.split())
        self.assertIn(" M scripts/validate.sh", git(repo, "status", "--porcelain").stdout)

    def test_a_commit_without_a_story_asks_for_one(self):
        repo = self.repo()
        code, out = self.sync(story=None)
        self.assertEqual(1, code)
        self.assertIn("needs --story", out)
        self.assertEqual(1, len(git(repo, "log", "--format=%H").stdout.split()))

    def test_a_hook_with_uncommitted_edits_is_kept_and_named_by_each_command(self):
        repo = self.repo()
        self.sync()
        path = repo / ".githooks" / "pre-push"
        edited = path.read_text() + "# local edit\n"
        path.write_text(edited)
        head = git(repo, "rev-parse", "HEAD").stdout
        for command, run in (("sync-hooks", lambda: self.sync(commit=False)), ("sync-hooks --commit", self.sync),
                             ("bootstrap", lambda: quiet(launcher.command_bootstrap, REPO_ROOT, repo, False))):
            with self.subTest(command):
                code, out = run()
                self.assertEqual(0, code, out)
                self.assertIn(f"{path} differs from the incoming copy and is a link or holds uncommitted work, so it is left unchanged", out)
                self.assertIn(f'To discard it, run `git -C "{repo}" checkout HEAD -- .githooks/pre-push`', out)
                self.assertEqual(edited, path.read_text())
                self.assertEqual(head, git(repo, "rev-parse", "HEAD").stdout)
        (repo / "scripts" / "smoke_runner.py").unlink()  # bootstrap added it, and this scratch OliverCode ships none
        path.rename(repo / "mine")
        path.symlink_to(repo / "mine")
        git(repo, "add", ".githooks/pre-push", "mine")
        git(repo, "commit", "-q", "--no-verify", "-m", "Link the hook")
        _, out = self.sync()
        self.assertIn("To discard it, delete the link, then run the command again", out)

    def test_uncommitted_hooks_that_already_match_the_template_are_committed_with_the_story(self):
        repo = self.repo()
        self.sync(commit=False)  # hooks written but left uncommitted, as an earlier update did
        self.assertNotEqual("", git(repo, "status", "--porcelain", "--", ".githooks").stdout)
        code, out = self.sync(story="7")  # a bare number is cited as #7, which the commit-msg gate reads (#1820)
        self.assertEqual(0, code, out)
        self.assertRegex(out, r"alpha: committed [0-9a-f]{7,}")
        self.assertEqual("", git(repo, "status", "--porcelain", "--", ".githooks").stdout)
        self.assertIn("(#7)", git(repo, "log", "-1", "--format=%B").stdout)

    def test_an_archived_repo_is_skipped_and_nothing_is_staged(self):
        repo = self.repo()
        with mock.patch.object(cmd_fleet._repo_state, "archived", return_value="archived"), \
                mock.patch.dict(os.environ, git_env(), clear=True):
            before = cmd_fleet._hook_snapshot(repo)
            cmd_fleet._install_hook_pair(repo, cmd_fleet.repo_gates.hook_templates(REPO_ROOT), False)
            _, out = quiet(cmd_fleet._commit_synced, "alpha", repo, before, "acme/widgets#7")
        self.assertIn("alpha: not committed, archived on GitHub", out)
        self.assertEqual(1, len(git(repo, "log", "--format=%H").stdout.split()))
        self.assertEqual("", git(repo, "diff", "--cached", "--name-only").stdout)

    def test_a_repo_with_no_commits_is_skipped(self):
        repo = scratch_repo(self.fleet / "alpha")
        code, out = self.sync()
        self.assertIn("alpha: not committed, the repo has no commits", out)
        self.assertEqual("", git(repo, "diff", "--cached", "--name-only").stdout)

    def test_without_commit_nothing_is_committed(self):
        repo = self.repo()
        code, out = self.sync(commit=False)
        self.assertEqual(0, code, out)
        self.assertNotIn("committed", out)
        self.assertEqual(1, len(git(repo, "log", "--format=%H").stdout.split()))
        self.assertTrue((repo / ".githooks" / "pre-commit").is_file())

    def test_a_second_run_has_nothing_to_commit(self):
        repo = self.repo()
        self.sync()
        _, out = self.sync()
        self.assertIn("alpha: nothing to commit", out)
        self.assertEqual(2, len(git(repo, "log", "--format=%H").stdout.split()))

    def test_a_named_repo_is_the_only_one_synced_and_the_only_one_committed(self):
        for commit in (False, True):
            with self.subTest(commit=commit):
                alpha, beta = self.repo(f"alpha-{commit}"), self.repo(f"beta-{commit}")
                beta_head = git(beta, "rev-parse", "HEAD").stdout
                code, out = self.sync(private={"alpha": alpha, "beta": beta}, repo=str(alpha), commit=commit)
                self.assertEqual(0, code)
                self.assertIn("[OK] alpha", out)
                self.assertTrue((alpha / ".githooks" / "pre-commit").is_file())
                self.assertEqual(commit, "" == git(alpha, "status", "--porcelain").stdout)
                self.assertFalse((beta / ".githooks").exists())
                self.assertEqual(beta_head, git(beta, "rev-parse", "HEAD").stdout)
                self.assertEqual("", git(beta, "status", "--porcelain").stdout)

    def test_the_command_line_passes_the_repo_path_to_sync(self):
        with mock.patch.object(launcher, "command_sync_hooks", return_value=0) as run, \
                mock.patch.object(sys, "argv", ["olivercode", "sync-hooks", "/x/alpha", "--commit", "--story", "acme/widgets#7"]):
            launcher.main()
        run.assert_called_once_with(launcher.OC_ROOT, True, "acme/widgets#7", "/x/alpha")

    def test_a_story_flag_with_no_value_or_without_a_commit_prints_usage_and_runs_nothing(self):
        for argv in (["update", "--story"], ["sync-hooks", "--commit", "--story"], ["sync-hooks", "--story", "acme/widgets#7"]):
            with self.subTest(argv=argv), mock.patch.object(launcher, "command_sync_hooks") as sync, mock.patch.object(launcher, "command_update") as update, \
                    mock.patch.object(sys, "argv", ["olivercode", *argv]):
                code, out = quiet(launcher.main)
            self.assertEqual(1, code)
            self.assertIn("Usage: olivercode", out)
            sync.assert_not_called()
            update.assert_not_called()

    def test_a_commit_the_repo_gates_refuse_is_reported_and_unstaged(self):
        repo = self.repo()
        real = gitfiles.run

        def refuse(path, *args, **kw):
            if args[0] == "commit":
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="[commit-msg] BLOCKED: refused\n")
            return real(path, *args, **kw)

        with mock.patch.object(gitfiles, "run", refuse):
            _, out = self.sync()
        self.assertIn("alpha: not committed, the repo's own gates refused it ([commit-msg] BLOCKED: refused)", out)
        self.assertEqual("", git(repo, "diff", "--cached", "--name-only").stdout)


class TestSyncHooksKeepsChecks(CommitCase):
    """A sync or bootstrap that would drop a check replaces no hook until the user deletes the named file (#1635)."""

    def hook(self, repo, name="pre-commit", template=None, extra="", commit=True):
        """Give the repo a hook built from TEMPLATE (its own name by default) with EXTRA appended, committed unless told otherwise."""
        path = repo / ".githooks" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text((TEMPLATES / (template or name)).read_text() + extra)
        path.chmod(0o755)
        git(repo, "config", "core.hooksPath", ".githooks")
        if commit:
            git(repo, "add", f".githooks/{name}")
            git(repo, "commit", "-q", "--no-verify", "-m", f"Add {name}")
        return path

    def state(self, repo):
        """Every file in the checkout with its bytes, plus HEAD, the index and the hooks path."""
        files = {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(repo).parts}
        return (files, git(repo, "rev-parse", "HEAD").stdout, git(repo, "status", "--porcelain").stdout,
                git(repo, "config", "--get", "core.hooksPath", check=False).stdout)

    def assert_kept(self, repo, *said, **kwargs):
        before = self.state(repo)
        code, out = self.sync(**kwargs)
        self.assertEqual(0, code, out)
        self.assertEqual(before, self.state(repo), out)
        for words in said:
            self.assertIn(words, out)
        self.assertIn("alpha: nothing was written or committed", out)
        self.assertIn("1 kept.", out)
        self.assertNotIn("[OK] alpha", out)
        return out

    def test_each_check_that_would_go_is_named_with_its_file_and_every_hook_stays(self):
        repo = self.repo()
        path = self.hook(repo, extra='GATE_NAME="Size ratchet"\nGATE_NAME="Duplicate text"\n')
        self.hook(repo, "pre-push", extra="# older\n")
        for from_update in ("", "1"):
            with mock.patch.dict(os.environ, {cmd_fleet.FROM_UPDATE_ENV: from_update}):
                out = self.assert_kept(repo, commit=False)
            for check in ("Size ratchet", "Duplicate text"):
                self.assertIn(f'the check "{check}" would go, because the new hook does not hold it. To accept the loss, delete {path}', out)
        self.assertFalse((repo / ".githooks" / "commit-msg").exists())

    def test_a_private_repos_personal_data_check_is_named_like_any_other(self):
        repo = self.repo()
        path = self.hook(repo, template="pre-commit")
        out = self.assert_kept(repo, 'the check "PII" would go', f"delete {path}")
        self.assertEqual(1, out.count("would go"), out)

    def test_a_size_baseline_cap_under_a_shared_check_name_is_named(self):
        repo = self.repo()
        path = self.hook(repo, "commit-msg", extra="# SIZE-RAISE-1. A raise over the cap blocks.\n")
        self.assert_kept(repo, 'the check "Size baseline cap" would go', f"delete {path}")

    def test_a_hook_git_runs_from_another_folder_counts_as_a_check_that_would_go(self):
        repo = self.repo()
        shared = self.tmp / "shared-hooks"
        shared.mkdir()
        for folder, configured in ((repo / ".git" / "hooks", None), (shared, str(shared))):
            with self.subTest(configured=configured):
                if configured:
                    git(repo, "config", "core.hooksPath", configured)
                hook = folder / "pre-commit"
                hook.write_text("#!/bin/sh\nexit 0\n")
                hook.chmod(0o755)
                self.assert_kept(repo, f"the hook {hook} would go", f"delete {hook}")
                hook.unlink()
                code, out = self.sync(commit=False)
                self.assertEqual(0, code, out)
                self.assertEqual(".githooks", git(repo, "config", "--get", "core.hooksPath").stdout.strip())
                git(repo, "config", "--unset", "core.hooksPath")
                shutil.rmtree(repo / ".githooks")

    def test_a_kept_repo_gets_no_runner_update_and_no_commit(self):
        repo = self.repo()
        (self.oc / "scripts" / "lib").mkdir(parents=True)
        shutil.copy(RUNNER, self.oc / "scripts" / "lib" / "smoke_runner.py")
        (repo / "scripts").mkdir()
        (repo / "scripts" / "smoke_runner.py").write_text("# older\n")
        (repo / "scripts" / "validate.sh").write_bytes(VALIDATE_WITH_BLOCK)
        git(repo, "add", "scripts")
        git(repo, "commit", "-q", "--no-verify", "-m", "Add scripts")
        self.hook(repo, extra='GATE_NAME="Size ratchet"\n')
        self.hook(repo, "pre-push", commit=False)  # uncommitted and equal to the template, which a sync would commit
        out = self.assert_kept(repo, 'the check "Size ratchet" would go')
        self.assertNotIn("[COMMIT]", out)

    def test_a_hook_the_shared_source_did_not_build_is_kept(self):
        older = "#!/usr/bin/env bash\n# Pre-commit hook: public repos.\n# Generated by the repo's hook generator.\nexit 0\n"
        repo = self.repo()
        (self.oc / "scripts" / "lib").mkdir(parents=True)  # bootstrap gives the repo a runner, which sync then compares
        shutil.copy(RUNNER, self.oc / "scripts" / "lib" / "smoke_runner.py")
        for name, text in (("pre-commit", "#!/bin/sh\nnpm test\n"), ("pre-commit-private", "stale\n"),
                           ("pre-push", "#!/bin/sh\nexit 0\n"), ("pre-commit", older)):
            with self.subTest(name=name, text=text):
                path = repo / ".githooks" / name
                path.parent.mkdir(exist_ok=True)
                path.write_text(text)
                git(repo, "config", "core.hooksPath", ".githooks")
                self.assert_kept(repo, f"{path} is not a hook OliverCode's shared source built", "its checks cannot be listed")
                code, out = quiet(launcher.command_bootstrap, REPO_ROOT, repo, False)
                self.assertEqual(0, code, out)
                if name != "pre-commit-private":  # bootstrap neither writes nor deletes that file
                    self.assertIn("its checks cannot be listed", out)
                self.assertEqual(text, path.read_text())
                path.unlink()

    def test_bootstrap_keeps_the_hooks_names_the_checks_and_stamps_the_rest(self):
        repo = self.repo()
        path = self.hook(repo, extra='GATE_NAME="Size ratchet"\n')
        before = path.read_bytes()
        code, out = quiet(launcher.command_bootstrap, REPO_ROOT, repo, False)
        self.assertEqual(0, code, out)
        self.assertIn(f'[KEPT] the check "Size ratchet" would go, because the new hook does not hold it. To accept the loss, delete {path}', out)
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(["pre-commit"], [p.name for p in (repo / ".githooks").iterdir()])
        self.assertTrue((repo / "QUALITY_BASELINE.md").is_file())
        path.unlink()
        code, out = quiet(launcher.command_bootstrap, REPO_ROOT, repo, False)
        self.assertNotIn("[KEPT]", out)
        self.assertEqual((TEMPLATES / "pre-commit").read_bytes(), path.read_bytes())

    def test_deleting_the_named_file_accepts_the_loss_with_or_without_commit(self):
        repo = self.repo()
        for commit, remove in ((False, "unlink"), (True, "unlink"), (True, "git rm")):
            with self.subTest(commit=commit, remove=remove):
                paths = [self.hook(repo, extra='GATE_NAME="Size ratchet"\n'),
                         self.hook(repo, "pre-commit-private", extra='GATE_NAME="Duplicate text"\n')]
                self.assert_kept(repo, 'the check "Size ratchet" would go', 'the check "Duplicate text" would go', commit=commit)
                for path in paths:
                    path.unlink() if remove == "unlink" else git(repo, "rm", "-q", str(path))
                head = git(repo, "rev-parse", "HEAD").stdout
                code, out = self.sync(commit=commit)
                self.assertEqual(0, code, out)
                self.assertEqual((TEMPLATES / "pre-commit-private").read_bytes(), paths[0].read_bytes())
                self.assertFalse(paths[1].exists())
                if commit:
                    self.assertRegex(out, r"alpha: committed [0-9a-f]{7,}")
                    self.assertEqual("", git(repo, "status", "--porcelain").stdout)
                else:
                    self.assertEqual(head, git(repo, "rev-parse", "HEAD").stdout)
                    git(repo, "add", "-A")
                    git(repo, "commit", "-q", "--no-verify", "-m", "Take the new hooks")

    def test_bootstrap_updates_an_earlier_shipped_copy_and_keeps_work_made_by_hand(self):
        repo = self.repo()
        scratch_repo(self.oc)
        (self.oc / "shared").mkdir()
        names = ("edited.md", "older.md", "uncommitted.md")  # the edited one comes first, so the rest show they are still written
        (self.oc / "shared" / "project-bootstrap-manifest.json").write_text(json.dumps(
            {"templatedFiles": [{"source": "source.md", "target": name, "mode": "strict"} for name in names]}))
        for text in ("first\n", "second\n"):
            (self.oc / "source.md").write_text(text)
            git(self.oc, "add", "source.md")
            git(self.oc, "commit", "-q", "--no-verify", "-m", "Ship a version")
        (repo / "edited.md").write_text("mine\n")
        (repo / "older.md").write_text("first\n")
        git(repo, "add", "edited.md", "older.md")
        git(repo, "commit", "-q", "--no-verify", "-m", "Add managed files")
        (repo / "uncommitted.md").write_text("first\n")
        code, out = quiet(launcher.command_bootstrap, self.oc, repo, False)
        self.assertEqual(0, code, out)
        self.assertEqual(["mine\n", "second\n", "first\n"], [(repo / name).read_text() for name in names])
        self.assertIn(f"[KEPT] {repo / 'edited.md'} matches no shipped version", out)
        self.assertIn(f"[KEPT] {repo / 'uncommitted.md'} differs from the incoming copy", out)

    def test_bootstrap_updates_an_earlier_built_hook_and_keeps_a_committed_edit(self):
        repo = self.repo()
        scratch_repo(self.oc)
        (self.oc / "shared").mkdir()
        (self.oc / "shared" / "project-bootstrap-manifest.json").write_text(json.dumps(
            {"templatedFiles": [{"source": "core/templates/project/pre-push", "target": ".githooks/pre-push", "mode": "strict"}]}))
        source = self.oc / "core" / "hooks" / "pre-push.sh"
        source.parent.mkdir(parents=True)
        (self.oc / "scripts").mkdir()
        (self.oc / "scripts" / "build-hooks.py").write_text(
            "from pathlib import Path\nroot = Path(__file__).resolve().parent.parent\n"
            "(root / 'core/templates/project/pre-push').write_bytes((root / 'core/hooks/pre-push.sh').read_bytes())\n")
        first, second = (f"# Generated from a shared hook source\n# {word}\n" for word in ("first", "second"))
        for text in (first, second):
            source.write_text(text)
            git(self.oc, "add", "core/hooks", "scripts")
            git(self.oc, "commit", "-q", "--no-verify", "-m", "Ship a hook")
        for held, left in ((first, second), (first + "true\n", first + "true\n")):
            with self.subTest(held=held):
                path = self.hook(repo, "pre-push", commit=False)
                path.write_text(held)
                git(repo, "add", ".githooks")
                git(repo, "commit", "-q", "--no-verify", "-m", "Hold a hook")
                code, out = quiet(launcher.command_bootstrap, self.oc, repo, False)
                self.assertEqual(0, code, out)
                self.assertEqual(left, path.read_text())
                self.assertEqual(held == left, f"[KEPT] {path} matches no shipped version" in out, out)

    def test_nothing_is_written_through_a_link_that_leaves_the_repo(self):
        (self.oc / "scripts" / "lib").mkdir(parents=True)
        shutil.copy(RUNNER, self.oc / "scripts" / "lib" / "smoke_runner.py")
        older = (TEMPLATES / "pre-push").read_bytes() + b"# an older build\n"
        # The path that links out, what the target holds (None for no file, "dir" for an empty folder) and whether sync-hooks writes the path.
        for number, (rel, held, synced) in enumerate((("scripts/validate.sh", VALIDATE_WITH_BLOCK, True), (".githooks/pre-push", older, True),
                                                      ("scripts/smoke_runner.py", RUNNER.read_bytes(), True), (".githooks", "dir", True),
                                                      ("QUALITY_BASELINE.md", b"theirs\n", False), ("CLAUDE.md", None, False))):
            with self.subTest(rel):
                shutil.rmtree(self.fleet / "alpha", ignore_errors=True)
                repo = self.repo()
                target = self.tmp / f"outside-{number}"
                if held == "dir":
                    target.mkdir()
                elif held is not None:
                    target.write_bytes(held)
                (repo / rel).parent.mkdir(exist_ok=True)
                (repo / rel).symlink_to(target)
                runs = [lambda: quiet(launcher.command_bootstrap, REPO_ROOT, repo, False)]
                if synced:
                    runs.insert(0, lambda: self.sync(commit=False))
                    self.assertFalse(cmd_fleet.hook_plan(self.oc, repo, True, cmd_fleet.repo_gates.hook_templates(self.oc)).hooks)  # the daily repair
                for run in runs:
                    code, out = run()
                    self.assertEqual(0, code, out)
                    self.assertIn("leads outside the repo", out)
                    self.assertIn(str(repo / rel), out)
                    if held == "dir":
                        self.assertEqual([], list(target.iterdir()))
                    else:
                        self.assertEqual(held, target.read_bytes() if target.exists() else None)

    def test_an_older_hook_that_holds_no_other_check_is_synced(self):
        repo = self.repo()
        path = self.hook(repo, template="pre-commit-private", extra="# an older build\n")
        code, out = self.sync()
        self.assertEqual(0, code, out)
        self.assertNotIn("[KEPT]", out)
        self.assertRegex(out, r"alpha: committed [0-9a-f]{7,}")
        self.assertEqual((TEMPLATES / "pre-commit-private").read_bytes(), path.read_bytes())


# Logs every call and answers only the two reads sync-hooks makes. acme/hidden cannot be read.
FAKE_GH = """#!/bin/sh
echo "$*" >> "$FAKE_GH_LOG"
case "$*" in
  *acme/hidden*) echo "HTTP 404" >&2; exit 1;;
  "api repos/acme/secret --jq .visibility") echo private;;
  "api repos/"*" --jq .visibility") echo public;;
  "repo view acme/old --json isArchived") echo '{"isArchived": true}';;
  "repo view "*" --json isArchived") echo '{"isArchived": false}';;
  *) exit 1;;
esac
"""
# Built at runtime so this file never holds a value the secret gates would match.
FAKE_KEY = "ghp_" + "a" * 36


class TestSyncHooksAdopted(ScratchHome):
    """Every repo under repoRoot that holds QUALITY_BASELINE.md is synced, with no list naming it (#1599)."""

    def setUp(self):
        super().setUp()
        (self.oc / "core" / "templates").mkdir(parents=True)
        shutil.copytree(TEMPLATES, self.oc / "core" / "templates" / "project")
        self.fleet = self.tmp / "fleet"
        self.fleet.mkdir()
        config = self.tmp / "olivercode.local.json"
        config.write_text(json.dumps({"repoRoot": str(self.fleet), "otherDeviceRepos": ["elsewhere"], "otherDeviceOwners": ["otherco"]}))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name, body in (("gh", FAKE_GH), ("launcher", "#!/bin/sh\nexit 0\n")):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.gh_log = self.tmp / "gh.log"
        env = mock.patch.dict(os.environ, {
            **git_env(), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_LOG": str(self.gh_log),
            "OLIVERCODE_LOCAL_CONFIG": str(config), "OLIVERCODE_HOME": str(self.tmp / "ochome"),
            "OLIVERCODE_ARCHIVED": "on", "OLIVERCODE_LAUNCHER": str(bin_dir / "launcher")}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        cmd_fleet._repo_state._said.clear()

    def repo(self, name, *, adopted=True, slug=None, path=None):
        repo = scratch_repo(self.fleet / (path or name), branch="main")
        (repo / "README").write_text("hello\n")
        if adopted:
            (repo / "QUALITY_BASELINE.md").write_text("baseline\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "--no-verify", "-m", "First commit")
        git(repo, "remote", "add", "origin", f"https://github.com/{slug or 'acme/' + name}.git")
        return repo

    def sync(self, private=None, **kwargs):
        with mock.patch.object(cmd_fleet, "_private_repos", return_value=private or {}):
            return quiet(launcher.command_sync_hooks, self.oc, **kwargs)

    def files(self, repo):
        """Every file in the checkout, .git included, with its bytes."""
        return {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*") if p.is_file()}

    def hook_is(self, repo, template):
        self.assertEqual((TEMPLATES / template).read_bytes(), (repo / ".githooks" / "pre-commit").read_bytes(), repo.name)

    def test_every_adopted_repo_is_synced_then_reported_current(self):
        open_repo, secret = self.repo("open"), self.repo("secret")
        hidden, nested = self.repo("hidden"), self.repo("nested", path="group/nested")
        local = self.repo("local")
        git(local, "remote", "remove", "origin")
        listed = self.repo("listed", adopted=False)
        code, out = self.sync({"listed": listed})
        self.assertEqual(0, code, out)
        for repo, template in ((open_repo, "pre-commit"), (secret, "pre-commit-private"), (hidden, "pre-commit"),
                               (nested, "pre-commit"), (local, "pre-commit"), (listed, "pre-commit-private")):
            self.hook_is(repo, template)
            self.assertEqual(".githooks", git(repo, "config", "--get", "core.hooksPath").stdout.strip())
            self.assertEqual(1, out.count(f"[OK] {repo.name}: "), out)
        self.assertIn("hidden: public-variant hook synced, hooksPath set (public because gh could not read", out)
        self.assertIn("6 target(s) synced, 0 skipped.", out)
        code, out = self.sync({"listed": listed})
        self.assertIn("open: public-variant hooks current", out)
        self.assertIn("secret: private-variant hooks current", out)
        self.assertIn("0 target(s) synced, 0 skipped, 6 already current.", out)

    def test_other_repos_keep_every_file_and_are_named_as_skipped(self):
        plain = self.repo("plain", adopted=False)
        husky = self.repo("husky")
        (husky / ".husky").mkdir()
        (husky / ".husky" / "pre-commit").write_text("true\n")
        git(husky, "config", "core.hooksPath", ".husky")
        listed = self.repo("listed", path="_archive/listed")
        git(listed, "config", "core.hooksPath", ".git/../own")
        (listed / "own").mkdir()
        (listed / "own" / "pre-push").write_text("true\n")
        named = self.repo("elsewhere")
        owned = self.repo("theirs", slug="otherco/theirs")
        old = self.repo("old")
        stored = self.repo("stored", path="_archive/stored")
        worktree = self.fleet / "linked"
        git(self.repo("plain-two", adopted=False), "worktree", "add", "-q", str(worktree))
        repos = [plain, husky, named, owned, old, stored, worktree]
        before = {repo: self.files(repo) for repo in repos}
        code, out = self.sync()
        self.assertEqual(0, code, out)
        for repo, words in ((plain, "[SKIP] plain: no QUALITY_BASELINE.md"), (husky, "[SKIP] husky: it runs its own hooks path, .husky"),
                            (named, "[SKIP] elsewhere: it belongs to another device"), (owned, "[SKIP] theirs: it belongs to another device"),
                            (old, "skip old: archived on GitHub"), (worktree, "[SKIP] linked: a linked worktree")):
            self.assertIn(words, out)
        self.assertEqual(before, {repo: self.files(repo) for repo in repos})
        self.assertNotIn("stored", out)
        self.assertIn("0 target(s) synced, 7 skipped.", out)

    def test_a_sync_that_update_starts_writes_into_no_adopted_repo_outside_private_repos(self):
        differs, listed = self.repo("differs"), self.repo("listed")
        level = self.repo("level")
        cmd_fleet._install_hook_pair(level, TEMPLATES, private_repo=False)
        before = {repo: self.files(repo) for repo in (differs, level)}
        with mock.patch.dict(os.environ, {cmd_fleet.FROM_UPDATE_ENV: "1"}):
            code, out = self.sync({"listed": listed}, commit=True, story="acme/widgets#7")
        self.assertEqual(0, code, out)
        self.assertEqual(before, {repo: self.files(repo) for repo in (differs, level)})
        self.assertIn(f"[NOT SYNCED] differs: the hooks in {differs} differ", out)
        self.assertIn("Sync with: olivercode sync-hooks", out)
        self.assertIn("level: public-variant hooks current", out)
        self.assertNotIn("level: committed", out)
        self.assertIn("listed: committed", out)
        self.hook_is(listed, "pre-commit-private")

    def with_runner(self, repo, text="# an older runner\n"):
        """Give the fake OliverCode a history holding `text` as an earlier runner and the real runner as its copy, and the repo a
        committed copy holding `text`, which is therefore a shipped version (#1645)."""
        if not (self.oc / ".git").exists():
            scratch_repo(self.oc)
        path = self.oc / "scripts" / "lib" / "smoke_runner.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(self.oc, "add", "-A"); git(self.oc, "commit", "-q", "--allow-empty", "-m", "Ship an earlier runner")
        shutil.copy(RUNNER, path)
        git(self.oc, "add", "-A"); git(self.oc, "commit", "-q", "--allow-empty", "-m", "Ship the runner")
        copy = repo / "scripts" / "smoke_runner.py"
        copy.parent.mkdir(exist_ok=True)
        copy.write_text(text)
        git(repo, "add", "scripts/smoke_runner.py")
        git(repo, "commit", "-q", "--no-verify", "-m", "Add the runner")
        return copy

    def test_an_older_runner_is_updated_named_and_committed(self):
        repo = self.repo("open")
        cmd_fleet._install_hook_pair(repo, TEMPLATES, private_repo=False)
        git(repo, "add", ".githooks")
        git(repo, "commit", "-q", "--no-verify", "-m", "Add hooks")
        copy = self.with_runner(repo)
        code, out = self.sync(commit=True, story="acme/widgets#7")
        self.assertEqual(0, code, out)
        self.assertIn("[OK] open: public-variant hooks current, scripts/smoke_runner.py updated", out)
        self.assertEqual(RUNNER.read_bytes(), copy.read_bytes())
        self.assertIn("open: committed", out)
        self.assertEqual(["scripts/smoke_runner.py"], git(repo, "show", "--name-only", "--format=", "HEAD").stdout.split())
        self.assertIn("Sync the managed test runner from OliverCode", git(repo, "log", "-1", "--format=%B").stdout)
        self.assertEqual("", git(repo, "status", "--porcelain").stdout)
        _, out = self.sync()
        self.assertNotIn("smoke_runner", out)
        self.assertIn("1 already current.", out)

    def test_an_uncommitted_runner_edit_is_kept_and_not_committed(self):
        repo = self.repo("open")
        copy = self.with_runner(repo)
        copy.write_text("# the owner's own edit\n")
        head = git(repo, "rev-parse", "HEAD").stdout
        _, out = self.sync(commit=True, story="acme/widgets#7")
        self.assertIn("open: not committed, scripts/smoke_runner.py already had uncommitted changes", out)
        self.assertEqual("# the owner's own edit\n", copy.read_text())
        self.assertEqual(head, git(repo, "rev-parse", "HEAD").stdout)
        git(repo, "commit", "-q", "--no-verify", "-am", "Keep the edit")
        copy.write_text("# an older runner\n")  # a shipped version, put there by hand and not committed
        _, out = self.sync()
        self.assertIn(f"[KEPT] open: {copy} differs from the incoming copy", out)
        self.assertEqual("# an older runner\n", copy.read_text())

    def test_a_runner_copy_no_shipped_version_holds_is_left_and_named(self):
        """OliverCode's history holds no such copy, so the owner's edit stays and is named, and the hooks are still synced (#1645)."""
        repo = self.repo("open")
        (self.oc / "scripts" / "lib").mkdir(parents=True)
        shutil.copy(RUNNER, self.oc / "scripts" / "lib" / "smoke_runner.py")
        (repo / "scripts").mkdir()
        copy = repo / "scripts" / "smoke_runner.py"
        copy.write_text("# an earlier runner\n")
        git(repo, "add", "scripts/smoke_runner.py")
        git(repo, "commit", "-q", "--no-verify", "-m", "Add the runner")
        code, out = self.sync(commit=True, story="acme/widgets#7")
        self.assertEqual(0, code, out)
        self.assertIn(f"[NOT SYNCED] open: scripts/smoke_runner.py in {repo} matches no shipped copy, so it is left unchanged", out)
        self.assertEqual("# an earlier runner\n", copy.read_text())
        self.assertNotIn("smoke_runner.py updated", out)
        self.assertNotIn("scripts/smoke_runner.py", git(repo, "log", "-1", "--name-only", "--format=").stdout)
        outside = self.tmp / "outside"
        outside.write_text("theirs\n")
        outside.chmod(0o600)
        copy.unlink()
        copy.symlink_to(outside)
        _, out = self.sync(commit=True, story="acme/widgets#7")
        self.assertIn("open: not committed, scripts/smoke_runner.py already had uncommitted changes", out)
        self.assertEqual(("theirs\n", 0o600), (outside.read_text(), outside.stat().st_mode & 0o777))

    def test_a_repo_with_no_runner_is_given_none(self):
        repo = self.repo("open")
        (self.oc / "scripts" / "lib").mkdir(parents=True)
        shutil.copy(RUNNER, self.oc / "scripts" / "lib" / "smoke_runner.py")
        code, out = self.sync()
        self.assertEqual(0, code, out)
        self.assertFalse((repo / "scripts" / "smoke_runner.py").exists())
        self.assertNotIn("smoke_runner", out)

    def test_update_names_an_older_runner_outside_private_repos_and_leaves_it(self):
        level, both = self.repo("level"), self.repo("both")
        cmd_fleet._install_hook_pair(level, TEMPLATES, private_repo=False)
        self.with_runner(level)
        self.with_runner(both)
        before = {repo: self.files(repo) for repo in (level, both)}
        with mock.patch.dict(os.environ, {cmd_fleet.FROM_UPDATE_ENV: "1"}):
            code, out = self.sync()
        self.assertEqual(0, code, out)
        self.assertEqual(before, {repo: self.files(repo) for repo in (level, both)})
        self.assertIn(f"[NOT SYNCED] level: scripts/smoke_runner.py in {level} differs", out)
        self.assertIn(f"[NOT SYNCED] both: the hooks and scripts/smoke_runner.py in {both} differ,", out)

    def test_update_marks_the_sync_it_starts(self):
        seen = []
        with mock.patch("lib.update_state.problem", return_value=None), mock.patch("lib.update_state.rewritten", return_value=False), \
                mock.patch.object(cmd_fleet.agent_loop, "append_run_log"), \
                mock.patch.object(cmd_fleet.subprocess, "run",
                                  side_effect=lambda argv, **kw: seen.append((argv[-1], kw.get("env") or {})) or mock.Mock(returncode=0)):
            quiet(cmd_fleet.command_update, self.oc)
        self.assertEqual(["sync-hooks"], [last for last, env in seen if env.get(cmd_fleet.FROM_UPDATE_ENV)])

    def test_an_update_from_an_older_release_is_known_by_its_command_line(self):
        parent = self.tmp / "olivercode"
        child = (f"import sys; sys.path.insert(0, {str(REPO_ROOT / 'scripts')!r}); "
                 "from lib import cmd_fleet; print(cmd_fleet._run_by_update())")
        parent.write_text(f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {child!r}], check=True)\n")
        for args, expected in ((["update"], "True"), (["update", "--story", "acme/widgets#7"], "True"), (["sync-hooks"], "False")):
            ran = subprocess.run([sys.executable, str(parent), *args], capture_output=True, text=True, check=True)
            self.assertEqual(expected, ran.stdout.strip(), args)

    def test_a_synced_repo_refuses_a_planted_key_and_takes_an_ordinary_change(self):
        repo = self.repo("sandbox")
        self.sync()
        head = git(repo, "rev-parse", "HEAD").stdout
        (repo / "leak.txt").write_text(f"token={FAKE_KEY}\n")
        git(repo, "add", "leak.txt")
        refused = git(repo, "commit", "-q", "-m", "Add a setting (#1)", check=False)
        self.assertNotEqual(0, refused.returncode)
        self.assertIn("secret", (refused.stdout + refused.stderr).lower())
        self.assertEqual(head, git(repo, "rev-parse", "HEAD").stdout)
        git(repo, "rm", "-q", "-f", "leak.txt")
        (repo / "notes.md").write_text("hello again\n")
        git(repo, "add", "notes.md")
        passed = git(repo, "commit", "-q", "-m", "Update the greeting (#1)", check=False)
        self.assertEqual(0, passed.returncode, passed.stdout + passed.stderr)

    def test_past_work_is_left_alone_and_the_push_check_reads_only_new_commits(self):
        repo = self.repo("history")
        origin = scratch_repo(self.tmp / "origin.git", bare=True)
        # An old commit that today's gates would refuse: a push check that read it again would block.
        (repo / "old.txt").write_text(f"token={FAKE_KEY}\n")
        git(repo, "add", "old.txt")
        git(repo, "commit", "-q", "--no-verify", "-m", "WIP old work")
        git(repo, "remote", "set-url", "origin", str(origin))
        git(repo, "push", "-q", "origin", "main")
        past = git(repo, "log", "--format=%H").stdout.split()
        git(repo, "remote", "set-url", "origin", "https://github.com/acme/history.git")
        self.sync(commit=True, story="acme/widgets#7")
        git(repo, "remote", "set-url", "origin", str(origin))
        (repo / "notes.md").write_text("next\n")
        git(repo, "add", "notes.md")
        git(repo, "commit", "-q", "-m", "Next change (#2)")
        pushed = git(repo, "push", "origin", "main", check=False)
        self.assertEqual(0, pushed.returncode, pushed.stdout + pushed.stderr)
        self.assertIn("All gates passed", pushed.stdout + pushed.stderr)
        self.assertEqual(past, git(origin, "log", "--format=%H", "main").stdout.split()[-len(past):])
        calls = self.gh_log.read_text().splitlines()
        reads = ("api repos/acme/history --jq .visibility", "repo view acme/history --json isArchived",
                 "api users/acme --jq .type")  # the last is the commit gate asking whether the owner is a person
        self.assertEqual([], [call for call in calls if call not in reads])


if __name__ == "__main__":
    unittest.main()
