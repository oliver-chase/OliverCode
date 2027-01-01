"""`olivercode guide tour` (#1333): no saved setting's value is printed, the gate table parses, and each command's _lives file exists."""

import json
import os
import unittest
from unittest import mock
from _support import REPO_ROOT, quiet, temp_dir

from lib import cmd_guide, local_config  # noqa: E402
from lib import cli  # noqa: E402
from lib.cli import COMMANDS  # noqa: E402


class TestTour(unittest.TestCase):
    def test_each_setting_reads_saved_or_default_and_the_gate_table_parses(self):
        path = temp_dir(self) / "olivercode.local.json"  # the local config holds these saved values
        path.write_text(json.dumps({"privateRepos": {"sentinel-repo": "/sentinel/path"},
                                    "timeZone": "Sentinel/Zone", "maxBuilders": None, "engineBranch": "staging"}))
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(path)}))
        code, text = quiet(cmd_guide.command_guide, REPO_ROOT, "tour")
        self.assertEqual(0, code)
        lines = text.splitlines()
        for key in local_config.DEFAULTS:
            state = "saved" if key in ("privateRepos", "timeZone", "maxBuilders", "engineBranch") else "default"
            self.assertTrue(any(line.startswith(f"  {key} ({state}): ") for line in lines), key)
        self.assertNotRegex("\n".join(lines), "(?i)sentinel")
        self.assertTrue(all(step in text for step in cmd_guide.status_steps()) and "Issues on GitHub" in text)
        self.assertEqual([], [key for key in local_config.DEFAULTS if not cmd_guide.SETTING_LINES.get(key)])
        rows = cmd_guide.gate_rows(REPO_ROOT)
        self.assertTrue(rows)
        self.assertFalse({"Check", "Validation", "Daily record"} & {name for name, _ in rows})
        for cmd, fn in (("sync-hooks", "command_sync_hooks"), ("update", "command_update"), ("uninstall", "command_uninstall"), ("gh-limit", "command_gh_limit"), ("board", "command_fit")):
            lives = cmd_guide._lives(REPO_ROOT, cmd)  # the file must exist and hold the command's function, wherever it moves
            self.assertIn(f"def {fn}(", (REPO_ROOT / lives).read_text(encoding="utf-8"), cmd)

    def test_every_listed_command_exists_and_every_listed_guard_and_job_is_explained(self):
        listed = [name.split()[0] for _, names in cmd_guide.COMMAND_SETS for name in names.split(" · ")]
        self.assertEqual(sorted(cmd.split()[1] for cmd, _ in COMMANDS), sorted(listed))
        self.assertIn("promote", dict(cmd_guide.COMMAND_SETS)["Releases and documentation"].split(" · "))
        with mock.patch.object(cli, "SPEND_CAP", 250.0):  # the guide's heads down line and the help read the one cap
            self.assertIn("250 US dollars", cmd_guide.heads_down())
            self.assertEqual(2, cli.drain_help().count("250 US dollars"))
        self.assertIn(cli.drain_help(), [desc for _, desc in COMMANDS])
        from lib.launchd import install_jobs
        for name in [*(n for n, _ in cmd_guide.guard_rows(REPO_ROOT)), *(job.command for job in install_jobs())]:
            self.assertTrue(cmd_guide.explain(REPO_ROOT, name), name)
        skill = temp_dir(self) / "skills" / "demo"  # a description of several lines reads the same in the guide and the size check
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: demo\ndescription: >\n  Does a thing well.\n  Use when the owner asks.\nallowed-tools: x\n---\n", encoding="utf-8")
        from lib import context_budget
        self.assertEqual(context_budget.skill_description(skill / "SKILL.md").strip(), "Does a thing well. Use when the owner asks.")
        self.assertEqual(cmd_guide.skill_triggers(skill.parent.parent), [("demo", "Does a thing well. Use when the owner asks.")])
