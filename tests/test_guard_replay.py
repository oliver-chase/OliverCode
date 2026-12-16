"""One stored corpus of shell commands and the decision every command guard gave each."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, git, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
import pretool_guard  # noqa: E402
from lib import failure_log, main_checkout, policy  # noqa: E402

CORPUS = Path(__file__).with_name("guard_corpus.json")


def decisions(case, commands):
    """The kinds each guard gave every command, run from a main checkout with the default policy in a headless build, as {command: [kind, ...]} and the reasons beside them."""
    base = temp_dir(case, resolve=True)
    repo = scratch_repo(base / "repo", branch="main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    policy.write_default(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-verify", "-m", "first")
    env = {"OLIVERCODE_HOME": str(base / "home"), failure_log.HEADLESS_ENV: "1"}
    kinds, reasons = {}, {}
    with mock.patch.dict(os.environ, env), mock.patch.object(main_checkout, "fleet_roots", return_value=[repo]):
        for command in commands:
            found = pretool_guard.verdicts({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)})
            kinds[command] = [kind for kind, _ in found]
            reasons[command] = [why.replace(str(base), "<tmp>") for _, why in found]
    return kinds, reasons


class TestGuardReplay(unittest.TestCase):
    def test_every_guard_decides_as_recorded(self):
        recorded = json.loads(CORPUS.read_text(encoding="utf-8"))
        got, reasons = decisions(self, recorded)
        changed = [f"{command!r}: recorded {recorded[command]}, now {got[command]} {reasons[command]}"
                   for command in recorded if got[command] != recorded[command]]
        self.assertEqual([], changed, "A guard's decision changed. If a story names it, edit the command's row in tests/guard_corpus.json.")


if __name__ == "__main__":
    unittest.main()
