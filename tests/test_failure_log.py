"""failure_log: a log past twice its kept size keeps only its newest lines."""

from _maintain_case import Base
from lib import failure_log


class TestFailureLog(Base):
    def test_a_log_past_twice_its_kept_size_keeps_only_its_newest_lines(self):
        path = failure_log.log_path()
        path.write_text("".join(f"{i:040d}\n" for i in range(2 * failure_log.KEEP_LINES)))  # 41-byte lines, the floor's 40 bytes a line
        failure_log.record("Secrets", "BLOCKED", "r")
        lines = path.read_text().splitlines()
        self.assertEqual(failure_log.KEEP_LINES, len(lines))
        self.assertIn("Secrets", lines[-1])
