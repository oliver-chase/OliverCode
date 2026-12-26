"""Fleet and health commands do less work: a small failure log is never re-read."""

import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import failure_log  # noqa: E402


class TestScanSpeed(unittest.TestCase):
    def test_a_small_log_is_not_read_to_trim_it(self):
        log = temp_dir(self) / "f.log"
        log.write_text("x" * 30 + "\n")
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("read")):
            failure_log.trim(log, keep=1000)


if __name__ == "__main__":
    unittest.main()
