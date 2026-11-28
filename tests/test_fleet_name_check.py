"""A tracked file that names another of the owner's repos fails validate.sh, and a clean tree passes.

The names are the git checkouts directly under repoRoot and `privateRepos` in olivercode.local.json. Each test
writes its own root and config into a scratch folder, so no real owner name is needed and this machine's config is never read.
"""

import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, git, git_env, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import fleet_name_check  # noqa: E402


def make_repo(case, checkouts, files, private=()):
    """A scratch repo tracking `files`, under a repoRoot holding a checkout per name in `checkouts` and a config naming `private`."""
    root = temp_dir(case)
    for name in checkouts:
        (root / name / ".git").mkdir(parents=True)
    repo = scratch_repo(root / "repo")
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fixture")
    config = root / "local.json"
    config.write_text(json.dumps({"repoRoot": str(root), "privateRepos": {n: str(root / n) for n in private}}), encoding="utf-8")
    patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(config)})
    patch.start()
    case.addCleanup(patch.stop)
    return repo


def make_worktree(case, config=True, files=None):
    """(main, tree): a scratch checkout holding this code and a linked worktree of it. With `config`, only the main checkout gets
    olivercode.local.json, naming a checkout `widget-app` and a private repo `notes-vault`. The main checkout is the only one beside it."""
    base = temp_dir(case, resolve=True)
    main = scratch_repo(base / "home" / "olivercode")
    shutil.copytree(REPO_ROOT / "scripts" / "lib", main / "scripts" / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    for rel, text in (files or {}).items():
        (main / rel).write_text(text, encoding="utf-8")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "fixture")
    tree = base / "trees" / "tree"
    git(main, "worktree", "add", "-q", "-b", "side", str(tree))
    if config:
        (base / "repos" / "widget-app" / ".git").mkdir(parents=True)
        data = {"repoRoot": str(base / "repos"), "privateRepos": {"notes-vault": str(base / "notes-vault")}}
        (main / "olivercode.local.json").write_text(json.dumps(data), encoding="utf-8")
    return main, tree


def worktree_env():
    """The environment of a real builder: no variable names a config file, so the code finds it."""
    return {k: v for k, v in git_env().items() if k != "OLIVERCODE_LOCAL_CONFIG"}


def run_in(tree, code):
    """The JSON that `code` prints when it runs against the worktree's own scripts, with `names` as the module."""
    prelude = ("import json, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1] + '/scripts'); "
               "from lib import fleet_name_check as names; ")
    done = subprocess.run([sys.executable, "-B", "-c", prelude + code, str(tree)], cwd=tree, env=worktree_env(),
                          capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


NAMES_CODE = "print(json.dumps(names.fleet_names()))"
CHECK_CODE = "print(json.dumps(names.check_all(Path(sys.argv[1]))))"


class WorktreeTests(unittest.TestCase):
    def test_a_tracked_line_naming_a_private_repo_fails_in_a_worktree(self):
        _, tree = make_worktree(self, files={"note.md": "one\nsee acme/notes-vault\n"})
        self.assertFalse((tree / "olivercode.local.json").exists())
        failures = run_in(tree, CHECK_CODE)
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0].startswith("note.md:2 "), failures[0])

    def test_older_code_in_the_main_checkout_never_runs(self):
        main, tree = make_worktree(self)
        ran = main.parent / "ran"
        for source in (main / "scripts" / "lib").rglob("*.py"):
            source.write_text(f"open({str(ran)!r}, 'w').close()\n", encoding="utf-8")
        self.assertEqual(run_in(tree, NAMES_CODE), ["notes-vault", "widget-app"])
        self.assertFalse(ran.exists())

    def test_a_machine_with_no_names_anywhere_passes(self):
        _, tree = make_worktree(self, config=False, files={"note.md": "see acme/notes-vault\n"})
        self.assertEqual(run_in(tree, NAMES_CODE), [])
        self.assertEqual(run_in(tree, CHECK_CODE), [])

    def test_a_main_checkout_with_no_config_names_the_checkouts_beside_it(self):
        main, tree = make_worktree(self, config=False)
        (main.parent / "widget-app" / ".git").mkdir(parents=True)
        self.assertEqual(run_in(tree, NAMES_CODE), ["widget-app"])


class FleetNameCheckTests(unittest.TestCase):
    def test_a_tracked_line_naming_a_checkout_fails_with_file_and_line(self):
        repo = make_repo(self, ["widget-app"], {"docs/note.md": "one\nsee acme/widget-app for the rest\n"})
        failures = fleet_name_check.check_all(repo)
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0].startswith("docs/note.md:2 "), failures[0])

    def test_a_tracked_line_naming_a_private_repo_fails(self):
        repo = make_repo(self, [], {"docs/note.md": "see acme/notes-vault\n"}, private=["notes-vault"])
        self.assertEqual(len(fleet_name_check.check_all(repo)), 1)

    def test_a_bare_common_word_name_does_not_match_but_owner_name_does(self):
        repo = make_repo(self, ["docs", "site"], {"a.md": "docs/site/index.md and the docs\n", "b.md": "see acme/docs\n"})
        failures = fleet_name_check.check_all(repo)
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0].startswith("b.md:1 "), failures[0])

    def test_a_clean_tree_passes(self):
        repo = make_repo(self, ["widget-app"], {"docs/note.md": "nothing private here\n"})
        self.assertEqual(fleet_name_check.check_all(repo), [])

    def test_the_framework_name_and_short_names_are_not_other_repo_names(self):
        repo = make_repo(self, ["olivercode", "ab"], {"docs/note.md": "olivercode and ab appear\n"})
        self.assertEqual(fleet_name_check.check_all(repo), [])

    def test_a_longer_word_containing_a_name_does_not_match(self):
        repo = make_repo(self, ["widget-app"], {"docs/note.md": "widget-apps are plural\n"})
        self.assertEqual(fleet_name_check.check_all(repo), [])

    def test_a_machine_with_no_other_repo_has_no_names_to_find(self):
        repo = make_repo(self, [], {"docs/note.md": "widget-app appears but nothing names it\n"})
        self.assertEqual(fleet_name_check.check_all(repo), [])


if __name__ == "__main__":
    unittest.main()
