"""The suite starts with guards for gh, claude and osascript ahead on PATH (#1271)."""

import subprocess
import unittest

import _support


class TestExternalToolGuard(unittest.TestCase):
    def test_gh_claude_and_osascript_without_a_fake_exit_with_the_guard_status(self):
        for argv in (["gh", "api", "rate_limit"], ["claude", "-e", "x"], ["osascript", "-e", "x"]):
            result = subprocess.run(argv, capture_output=True, text=True)
            self.assertEqual(_support.GUARD_STATUS, result.returncode, argv[0])
            self.assertIn(f"unexpected call to {' '.join(argv)}", result.stderr)


if __name__ == "__main__":
    unittest.main()
