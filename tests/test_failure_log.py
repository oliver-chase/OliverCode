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

    def test_a_finding_that_trims_a_long_failure_log_keeps_the_cut_lines_in_backups(self):
        log = self.home / "failures.log"
        lines = [f"2026-11-01T00:00:0{n}Z\trepo\tgate\twhy {n}\n" for n in range(7)]
        log.write_text("".join(lines))
        failure_log.trim(log, keep=3)
        self.assertEqual(lines[-3:], log.read_text().splitlines(keepends=True))
        self.assertEqual(["".join(lines[:-3])], [p.read_text() for p in (self.home / "backups").iterdir()])

    def test_a_trim_whose_cut_lines_cannot_be_kept_leaves_the_log_whole(self):
        log = self.home / "failures.log"
        lines = [f"2026-11-01T00:00:0{n}Z\trepo\tgate\twhy {n}\n" for n in range(7)]
        log.write_text("".join(lines))
        (self.home / "backups").write_text("not a folder")
        failure_log.trim(log, keep=3)
        self.assertEqual("".join(lines), log.read_text())
