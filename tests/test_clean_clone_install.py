"""A blank clone installs and passes health with none of the owner's data (the fast half of scripts/qa/rehearse-install.sh)."""

import os
import subprocess
import unittest
from pathlib import Path

from _support import REAL_HOME, REPO_ROOT, git_env, load_script

leak_scan = load_script("scripts/qa/leak_scan.py")


class TestCleanCloneInstall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(__import__("tempfile").mkdtemp(prefix="olivercode-clean-clone-"))
        cls.clone = cls.tmp / "OliverCode"
        subprocess.run(["git", "clone", "-q", str(REPO_ROOT), str(cls.clone)], env=git_env(), check=True)
        cls.home = cls.tmp / "home"
        cls.home.mkdir()

    @classmethod
    def tearDownClass(cls):
        __import__("shutil").rmtree(cls.tmp, ignore_errors=True)

    def launcher(self, *args):
        env = git_env(HOME=str(self.home), OLIVERCODE_HOME=str(self.home / ".olivercode"), OLIVERCODE_LOCAL_CONFIG=os.devnull, OLIVERCODE_LAUNCHER=str(self.home / "no-launcher"))
        env["PATH"] = f"{self.clone / 'scripts'}{os.pathsep}{env.get('PATH', os.defpath)}"  # the clone is the one active checkout, not the owner's
        return subprocess.run(["python3", str(self.clone / "scripts" / "olivercode"), *args], capture_output=True, text=True, env=env)

    def test_install_then_health_exit_zero_with_no_local_config(self):
        install = self.launcher("install")
        self.assertEqual(install.returncode, 0, install.stdout + install.stderr)
        self.assertTrue((self.home / ".claude" / "CLAUDE.md").is_symlink())
        health = self.launcher("health")
        self.assertEqual(health.returncode, 0, health.stdout + health.stderr)

    def test_no_tracked_file_holds_this_machines_home_path(self):
        home = (REAL_HOME or "").rstrip("/")
        if len(home) < 2:
            self.skipTest("this machine's HOME is unset or the filesystem root, so it names no owner")
        self.assertEqual(leak_scan.tracked_hits(self.clone, leak_scan._pattern([home])), [])
