"""The fleet names and the pattern the engine-only gate refuses a file for.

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


def use_root(case, checkouts):
    """A repoRoot holding a checkout per name in `checkouts`, and a config naming it."""
    root = temp_dir(case)
    for name in checkouts:
        (root / name / ".git").mkdir(parents=True)
    config = root / "local.json"
    config.write_text(json.dumps({"repoRoot": str(root), "privateRepos": {}}), encoding="utf-8")
    patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(config)})
    patch.start()
    case.addCleanup(patch.stop)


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
CHECK_CODE = "print(json.dumps(bool(names.name_pattern(names.fleet_names()).search(Path(sys.argv[1], 'note.md').read_text()))))"


class WorktreeTests(unittest.TestCase):
    def test_a_tracked_line_naming_a_private_repo_fails_in_a_worktree(self):
        main, tree = make_worktree(self, files={"note.md": "one\nsee acme/notes-vault\n"})
        ran = main.parent / "ran"
        for source in (main / "scripts" / "lib").rglob("*.py"):
            source.write_text(f"open({str(ran)!r}, 'w').close()\n", encoding="utf-8")
        self.assertFalse((tree / "olivercode.local.json").exists())
        self.assertTrue(run_in(tree, CHECK_CODE))
        self.assertEqual(run_in(tree, NAMES_CODE), ["notes-vault", "widget-app"])
        self.assertFalse(ran.exists())  # older code in the main checkout never runs

    def test_a_machine_with_no_names_anywhere_passes(self):
        main, tree = make_worktree(self, config=False, files={"note.md": "see acme/notes-vault\n"})
        self.assertEqual(run_in(tree, NAMES_CODE), [])  # no names, so the gate builds no pattern and passes
        (main.parent / "widget-app" / ".git").mkdir(parents=True)
        self.assertEqual(run_in(tree, NAMES_CODE), ["widget-app"])  # a checkout beside the main checkout is named

    def test_a_bad_local_file_in_the_main_checkout_fails_with_one_line_naming_it(self):
        main, tree = make_worktree(self, config=False)
        for text in ("{", '{"repoRoot": 5}', "[]"):
            with self.subTest(text=text):
                (main / "olivercode.local.json").write_text(text, encoding="utf-8")
                with self.assertRaises(AssertionError) as failed:
                    run_in(tree, NAMES_CODE)
                self.assertIn("olivercode.local.json is unreadable", str(failed.exception))
                self.assertNotIn("Traceback", str(failed.exception))


class FleetNameCheckTests(unittest.TestCase):
    # (checkouts, files, the files that name a fleet repo)
    ROWS = (
        (["docs", "site"], {"a.md": "docs/site/index.md and the docs\n", "b.md": "see acme/docs\n"}, ["b.md"]),
        (["olivercode", "ab"], {"docs/note.md": "olivercode and ab appear\n"}, []),
        (["widget-app"], {"docs/note.md": "widget-apps are plural\n"}, []),
    )

    def test_each_name_check_row_fails_or_passes_as_its_files_say(self):
        for checkouts, files, expected in self.ROWS:
            with self.subTest(expected=expected):
                use_root(self, checkouts)
                names = fleet_name_check.fleet_names()
                pattern = fleet_name_check.name_pattern(names) if names else None
                self.assertEqual(expected, [rel for rel, text in files.items() if pattern and pattern.search(text)])


if __name__ == "__main__":
    unittest.main()
