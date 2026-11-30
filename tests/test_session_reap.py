"""What real work a process does, judged by the program it runs, so a waiting command never counts as work (#1613).

The chat-ending code that used this module is gone, so only the work rule is tested here.
"""

import sys
import unittest

from _support import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import session_reap  # noqa: E402


class Work(unittest.TestCase):
    def test_work_is_judged_by_the_program_and_never_by_a_waiting_command(self):
        for program, command in (("/bin/zsh", "/bin/zsh -c bash scripts/validate.sh"), ("/bin/bash", "/bin/bash -lc olivercode drain shop"),
                                 ("/opt/Python", "/opt/Python -c import time  # pytest"), ("grep", "grep -r validate.sh ."),
                                 ("/opt/Python", "/opt/Python /oc/scripts/olivercode watch shop"), ("node", "node /x/server.mjs mcp")):
            self.assertEqual("", session_reap.work(program, command), command)
        for program, command in (("node", "node /w/node_modules/.bin/jest"), ("pnpm", "pnpm test"), ("npm run ci", "npm run ci"),
                                 ("/usr/bin/make", "/usr/bin/make check"), ("claude", "claude -p build"),
                                 ("/opt/Python", "/opt/Python tests/test_a.py"), ("/bin/sh", "/bin/sh ./scripts/run-tests.sh")):
            self.assertTrue(session_reap.work(program, command, {"ci"}), command)


if __name__ == "__main__":
    unittest.main()
