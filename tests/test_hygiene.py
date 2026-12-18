"""hygiene.dead_weight and the monthly maintain question that carries it (#2006)."""

import os
import subprocess
import time
import unittest
from datetime import datetime

from _maintain_case import Base
from _support import git, git_env, scratch_repo
from lib import hygiene, limits, maintain, owner_queue


class TestStrayCopies(Base):
    def test_a_dated_name_is_not_a_sync_copy_and_a_numbered_one_is(self):
        repo = self.root / "app"
        scratch_repo(repo)
        (repo / "Report.pdf").write_text("r")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "x")
        (repo / "Report 2024.pdf").write_text("r")  # untracked, a dated document
        self.assertEqual([], hygiene.stray_copies(repo))
        (repo / "Report 2.pdf").write_text("r")  # the control: a real sync copy still matches
        self.assertEqual(["Report 2.pdf"], [c.path.name for c in hygiene.stray_copies(repo)])


class TestDeadWeight(Base):
    def make(self):
        repo = self.root / "app"
        scratch_repo(repo)
        (repo / "data").mkdir()
        rows = "".join(f"{i},x,\n" for i in range(20))
        (repo / "data" / "t.csv").write_text("id,name,note\n" + rows)  # 20 rows, note blank
        (repo / "data" / "short.csv").write_text("id,note\n1,\n2,\n")  # too few rows
        (repo / "data" / "plan_v1.md").write_text("old")
        (repo / "data" / "plan_v2.md").write_text("new")
        (repo / "data" / "orphan.txt").write_text("nobody names me")
        (repo / "data" / "café.txt").write_text("nobody names me either")  # git quotes a non-ASCII path unless core.quotepath is off (#2483)
        (repo / "data" / "used.txt").write_text("named by main.sh")
        (repo / "data" / "csv1.py").write_text("print(1)")  # numbered modules, both named by main.sh: not versions (#2046)
        (repo / "data" / "csv2.py").write_text("print(2)")
        (repo / "data" / "foo_v1.py").write_text("old")  # nothing names foo_v1, so it is the replaced twin (#2046)
        (repo / "data" / "foo_v2.py").write_text("new")
        (repo / "data" / "Lib.java").write_text("class Lib {}")  # a Java class read by Use.java through its stem
        (repo / "data" / "Use.java").write_text("class Use { Lib.call(); }")
        (repo / "data" / "Orphan.java").write_text("class Orphan {}")  # a Java class nothing reads
        (repo / "data" / "FooTest.java").write_text("class FooTest {}")  # a Java test file is never dead weight
        (repo / "main.sh").write_text("cat used.txt plan_v2.md plan_v1.md t.csv short.csv csv1.py csv2.py\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "x")
        old = time.time() - 90 * 86400
        for name in ("t.csv", "short.csv", "plan_v1.md", "plan_v2.md", "orphan.txt", "café.txt", "used.txt", "csv1.py", "csv2.py", "foo_v1.py", "foo_v2.py",
                     "Lib.java", "Use.java", "Orphan.java", "FooTest.java"):
            os.utime(repo / "data" / name, (old, old))
        return repo

    def test_blank_columns_unread_files_and_replaced_twins_are_listed_and_used_files_are_not(self):
        repo = self.make()
        found = "\n".join(hygiene.dead_weight(repo, time.time() + 90 * 86400))  # the commit is now, so look 90 days on
        self.assertIn("data/t.csv: column(s) note blank", found)
        self.assertIn("data/plan_v1.md: replaced by data/plan_v2.md, recommend delete", found)
        self.assertIn("data/foo_v1.py: replaced by data/foo_v2.py, recommend delete", found)
        self.assertIn("data/orphan.txt: no reader", found)
        self.assertIn("data/café.txt: no reader", found)
        self.assertIn("data/Orphan.java: no reader", found)
        for name in ("data/short.csv:", "data/used.txt:", "data/plan_v2.md:", "data/csv1.py:", "data/csv2.py:", "main.sh:", "data/Lib.java:", "data/FooTest.java:"):
            self.assertNotIn(name, found)
        self.assertNotIn("no reader", "\n".join(hygiene.dead_weight(repo, time.time())))  # an edit under 60 days old keeps a file off the list
        self.assertTrue((repo / "data" / "orphan.txt").exists())

    def test_maintain_queues_one_line_per_repo_on_the_monthly_day_only(self):
        self.make()
        self.assertEqual(maintain.check_dead_weight(self.cfg, True, datetime(2026, 12, 2)), [])
        self.assertEqual(maintain.check_dead_weight(self.cfg, False, datetime(2027, 3, maintain.MONTHLY_DAY)), [])
        found = maintain.check_dead_weight(self.cfg, True, datetime(2027, 3, maintain.MONTHLY_DAY))
        self.assertEqual(len(found), 1)
        self.assertIn("app: keep, archive or delete?", found[0].text)
        for i in range(12):  # no item is cut from the line, however many there are
            (self.root / "app" / "data" / f"gone{i}.txt").write_text("x")
            os.utime(self.root / "app" / "data" / f"gone{i}.txt", (0, 0))
        git(self.root / "app", "add", "-A")
        git(self.root / "app", "commit", "-q", "-m", "more")
        found = maintain.check_dead_weight(self.cfg, True, datetime(2027, 3, maintain.MONTHLY_DAY))
        self.assertTrue(all(f"data/gone{i}.txt" in found[0].text for i in range(12)))
        maintain._queue_decision(maintain._owner_step(found[0]))
        self.assertEqual(len(owner_queue.items()), 1)
        repo = self.root / "app"
        self.assertEqual([p.step for p in found], ["dead weight"])  # tests stay in proportion: no test line
        code, _ = limits.line_totals(repo)
        (repo / "tests").mkdir()
        (repo / "tests" / "test_main.py").write_text("x\n" * (2 * code + 1))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "tests")
        found = maintain.check_dead_weight(self.cfg, True, datetime(2027, 3, maintain.MONTHLY_DAY))
        self.assertEqual([p.step for p in found], ["dead weight", "test growth"])
        self.assertIn('run "do a cut"', found[1].text)
        self.assertEqual(maintain.check_dead_weight(self.cfg, True, datetime(2027, 3, 2)), [])


class TestStaleDocs(Base):
    def commit(self, repo, when, *paths):
        git(repo, "add", *paths)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "x"], env=git_env(GIT_COMMITTER_DATE=when), check=True, capture_output=True)

    def test_a_doc_that_trails_the_file_it_names_is_flagged_and_a_fresh_one_is_not(self):
        repo = self.root / "app"
        scratch_repo(repo)
        (repo / "docs").mkdir()
        (repo / "docs" / "A.md").write_text("See `run.sh`.")
        (repo / "docs" / "B.md").write_text("See `run.sh`.")
        (repo / "run.sh").write_text("1")
        (repo / "@types").mkdir()
        (repo / "@types" / "x.d.ts").write_text("1")
        self.commit(repo, "2026-01-01T00:00:00", "docs/A.md", "run.sh", "@types/x.d.ts")
        (repo / "run.sh").write_text("2")
        self.commit(repo, "2026-06-01T00:00:00", "run.sh", "docs/B.md")
        self.assertGreater(hygiene.last_changed(repo)["@types/x.d.ts"], 0)
        found = hygiene.stale_docs(repo)
        self.assertEqual(len(found), 1)
        self.assertIn("docs/A.md names run.sh", found[0])


class TestExclude(Base):
    def test_the_exclude_line_is_written_once_however_often_it_is_asked_for(self):
        repo = self.root / "app"
        scratch_repo(repo)
        (repo / ".git.nosync").mkdir()
        hygiene._exclude(repo)
        hygiene._exclude(repo)
        self.assertEqual(["/.git.nosync"], (repo / ".git.nosync" / "info" / "exclude").read_text().splitlines())


if __name__ == "__main__":
    unittest.main()
