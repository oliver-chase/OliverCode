"""`olivercode guide tour` never prints a saved setting's value (#1333)."""

import json
import os
import sys
import unittest
from unittest import mock
from _support import REPO_ROOT, quiet, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_guide, local_config  # noqa: E402


class LocalFile(unittest.TestCase):
    def save(self, values):
        """Point the local config at a scratch file that holds VALUES, and return its path."""
        path = temp_dir(self) / "olivercode.local.json"
        path.write_text(json.dumps(values))
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(path)}))
        return path


class TestTour(LocalFile):
    def _tour(self):
        code, text = quiet(cmd_guide.command_guide, REPO_ROOT, "tour")
        self.assertEqual(0, code)
        return text.splitlines()

    def test_each_setting_reads_saved_or_default_and_no_value_is_printed(self):
        self.save({"allowedAuthors": ["sentinel-login"], "privateRepos": {"sentinel-repo": "/sentinel/path"},
                   "timeZone": "Sentinel/Zone", "maxBuilders": None})
        lines = self._tour()
        for key in local_config.DEFAULTS:
            state = "saved" if key in ("allowedAuthors", "privateRepos", "timeZone", "maxBuilders") else "default"
            self.assertTrue(any(line.startswith(f"  {key} ({state}): ") for line in lines), key)
        self.assertNotRegex("\n".join(lines), "(?i)sentinel")
