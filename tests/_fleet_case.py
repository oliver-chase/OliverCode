"""The scratch HOME, checkout and launcher runner the launcher tests share."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, scratch_repo, temp_dir

LAUNCHER = REPO_ROOT / "scripts" / "olivercode"


def _launch(*args, cwd=REPO_ROOT, env=None):
    return subprocess.run([sys.executable, str(LAUNCHER), *args], capture_output=True, text=True, cwd=str(cwd), env=env)


class ScratchHome(unittest.TestCase):
    """A scratch HOME and checkout that no test can leave behind."""

    def setUp(self):
        self.tmp = temp_dir(self, "olivercode-fleetcmd-", resolve=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.oc = self.tmp / "oc"
        self.oc.mkdir()

    def add_skill(self, name, description="Does a thing."):
        folder = self.oc / "skills" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(
            f'---\nname: {name}\ndescription: "{description}"\n---\n\nBody.\n', encoding="utf-8")
        return folder


class CheckoutHomeCase(unittest.TestCase):
    """A test case whose home folder is a fresh temporary folder."""

    def setUp(self):
        self.tmp = temp_dir(self)
        self.enterContext(mock.patch.object(Path, "home", staticmethod(lambda: self.tmp)))
        repos = self.tmp / "repos"  # the repo root this test's install and placement read, so `_work` lands in the temp folder
        repos.mkdir()
        local = self.tmp / "olivercode.local.json"
        local.write_text(json.dumps({"repoRoot": str(repos)}))
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.tmp), "OLIVERCODE_HOME": str(self.tmp / "oc-home"),
                                                       "OLIVERCODE_LOCAL_CONFIG": str(local)}))
        self.root = self._make_checkout()

    def _make_checkout(self, path=None, init=True):
        """A throwaway OliverCode checkout with gates and one skill, so no test touches the real clone or its git config.

        init=True makes it a repo of its own; init=False only makes the folder, so it can sit inside another repo.
        """
        root = Path(path) if path else self.tmp / "checkout"
        if init:
            scratch_repo(root)
        else:
            root.mkdir(parents=True, exist_ok=True)
        (root / "skills" / "demo-skill").mkdir(parents=True)
        (root / "skills" / "demo-skill" / "SKILL.md").write_text("---\nname: demo-skill\n---\n")
        (root / "docs").mkdir()
        (root / "CLAUDE.md").write_text("rules\n")
        (root / "docs" / "VOICE.md").write_text("voice\n")
        (root / ".githooks").mkdir()
        (root / ".githooks" / "pre-commit").write_text("#!/bin/sh\n")
        (root / ".githooks" / "pre-commit").chmod(0o755)
        return root

    def _claude(self):
        (self.tmp / ".claude").mkdir(parents=True, exist_ok=True)
        return self.tmp / ".claude"
