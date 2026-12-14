"""failure_log: a log past twice its kept size keeps only its newest lines; saved_state: the versioned read and write of the home's files."""

from _maintain_case import Base
import json

from lib import failure_log, saved_state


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

    def test_a_file_from_before_the_version_reads_and_is_written_back_with_it(self):
        path = self.home / "bug-seen.json"
        path.write_text('{"a": 1}')
        self.assertEqual({"a": 1}, failure_log.read_json(path))  # read_json is saved_state.read
        self.assertTrue(saved_state.write(path, {"a": 2}))
        self.assertEqual({"a": 2, "v": 1}, json.loads(path.read_text()))

    def test_a_file_from_a_newer_version_is_read_and_left_as_it_is(self):
        path = self.home / "bug-seen.json"
        path.write_text('{"a": 1, "v": 9}')
        self.assertEqual({"a": 1, "v": 9}, saved_state.read(path))
        self.assertFalse(saved_state.write(path, {"a": 2}))
        self.assertEqual('{"a": 1, "v": 9}', path.read_text())

    def test_a_file_that_cannot_be_parsed_is_set_aside_but_a_path_outside_the_home_is_not(self):
        path, outside = self.home / "dispatch-claims.json", self.root / "settings.json"
        for each in (path, outside):
            each.write_text("{broken")
            self.assertEqual({}, failure_log.read_json(each))
        self.assertFalse(path.exists())
        self.assertEqual(["{broken"], [p.read_text() for p in (self.home / "backups").glob("dispatch-claims.json.bad-*")])
        self.assertEqual("{broken", outside.read_text())
        not_utf8 = self.home / "gh-calls.json"
        not_utf8.write_bytes(b"\xff\xfe{")
        self.assertEqual({}, failure_log.read_json(not_utf8))
        self.assertFalse(not_utf8.exists())
        self.assertEqual([b"\xff\xfe{"], [p.read_bytes() for p in (self.home / "backups").glob("gh-calls.json.bad-*")])

    def test_an_appended_row_carries_its_version(self):
        path = self.home / "owner-queue.jsonl"
        saved_state.append(path, {"k": 1})
        self.assertEqual([{"k": 1, "v": 1}], [json.loads(line) for line in path.read_text().splitlines()])
