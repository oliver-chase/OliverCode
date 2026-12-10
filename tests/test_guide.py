"""`olivercode guide tour` (#1333): no saved setting's value is printed, the gate table parses, and each command's _lives file exists."""

import json
import os
import sys
import unittest
from unittest import mock
from _support import REPO_ROOT, quiet, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cli, cmd_guide, local_config  # noqa: E402
from lib.cli import COMMANDS  # noqa: E402


class TestTour(unittest.TestCase):
    def test_the_usage_fits_each_line_in_100_columns(self):
        lines = quiet(cli.print_usage)[1].splitlines()
        self.assertEqual([], [line for line in lines if len(line) > 100])

    def test_each_setting_reads_saved_or_default_and_the_gate_table_parses(self):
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
        rows = cmd_guide.gate_rows(REPO_ROOT)
        self.assertTrue(rows)
        self.assertFalse({"Check", "Validation", "Daily record"} & {name for name, _ in rows})
        for cmd, path in (("sync-hooks", "cmd_fleet.py"), ("update", "update_state.py"), ("uninstall", "cmd_install.py"), ("gh-limit", "cmd_repo.py")):
            self.assertEqual(f"scripts/lib/{path}", cmd_guide._lives(REPO_ROOT, cmd), cmd)
        for cmd, _ in COMMANDS:
            self.assertTrue((REPO_ROOT / cmd_guide._lives(REPO_ROOT, cmd.split()[1])).is_file(), cmd)
