"""Startup-file PATH block: unreadable files keep their bytes and a plain one gets the block. Every test runs in a temp HOME."""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import launcher  # noqa: E402


class TestInstall(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self, "oc-shim-home-", resolve=True)
        self.enterContext(mock.patch.object(Path, "home", staticmethod(lambda: self.home)))
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home)}))

    def test_unreadable_startup_files_keep_their_bytes_and_a_plain_one_gets_the_block(self):
        files = [self.home / n for n in (".zshenv", ".bashrc", ".bash_profile")]
        raw = b"export A=1\xff\n"
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}):
            for f in files:
                f.write_bytes(raw)
            out = "\n".join(launcher.install_launcher(REPO_ROOT, []))
            for f in files:
                self.assertEqual(raw, f.read_bytes())
                self.assertIn(f"[SKIPPED] {f.name}", out)
            for f in files:
                f.unlink()
            files[0].write_text("export A=1\n", encoding="utf-8")
            launcher.install_launcher(REPO_ROOT, [])
        text = files[0].read_text(encoding="utf-8")
        self.assertTrue(text.startswith("export A=1\n") and launcher.BLOCK_START in text)


if __name__ == "__main__":
    unittest.main()
