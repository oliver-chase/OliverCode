"""The haiku brief lets model_guard pass a haiku subagent (#794)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
from lib import cmd_dispatch  # noqa: E402
import model_guard  # noqa: E402


class TestSplit(unittest.TestCase):
    def test_the_haiku_brief_lets_model_guard_pass_a_haiku_subagent(self):
        self.assertIn("Haiku", cmd_dispatch.headless_brief(9, {"title": "t", "body": "Size: S"}))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.jsonl"
            path.write_text(json.dumps({"message": {"role": "user", "content": cmd_dispatch.headless_brief(9, {"title": "t", "body": "Size: S"})}}) + "\n", encoding="utf-8")
            call = {"tool_name": "Agent", "tool_input": {"model": "haiku"}, "transcript_path": str(path)}
            self.assertEqual(model_guard.reason(call), "")
            path.write_text(json.dumps({"message": {"role": "user", "content": cmd_dispatch.headless_brief(9, {"title": "t", "body": "Size: M"})}}) + "\n", encoding="utf-8")
            self.assertIn("Sonnet", model_guard.reason(call))


if __name__ == "__main__":
    unittest.main()
