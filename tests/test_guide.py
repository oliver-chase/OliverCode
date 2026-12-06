"""`olivercode guide tour` never prints a saved setting's value (#1333)."""

import json
import os
import sys
import unittest
from unittest import mock
from _support import REPO_ROOT, quiet, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_guide, local_config  # noqa: E402


class TestTour(unittest.TestCase):
    def test_each_setting_reads_saved_or_default_and_no_value_is_printed(self):
        path = temp_dir(self) / "olivercode.local.json"  # the local config holds these saved values
        path.write_text(json.dumps({"privateRepos": {"sentinel-repo": "/sentinel/path"},
                                    "timeZone": "Sentinel/Zone", "maxBuilders": None}))
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(path)}))
        code, text = quiet(cmd_guide.command_guide, REPO_ROOT, "tour")
        self.assertEqual(0, code)
        lines = text.splitlines()
        for key in local_config.DEFAULTS:
            state = "saved" if key in ("privateRepos", "timeZone", "maxBuilders") else "default"
            self.assertTrue(any(line.startswith(f"  {key} ({state}): ") for line in lines), key)
        self.assertNotRegex("\n".join(lines), "(?i)sentinel")
        self.assertEqual([], [key for key in local_config.DEFAULTS if not cmd_guide.SETTING_LINES.get(key)])
        self.assertEqual(16, len(cmd_guide.gate_rows(REPO_ROOT)))
        self.assertFalse({"Check", "Validation", "Daily record"} & {name for name, _ in cmd_guide.gate_rows(REPO_ROOT)})
