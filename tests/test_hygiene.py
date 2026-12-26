"""hygiene.stale_docs."""

import subprocess
import unittest

from _maintain_case import Base
from _support import git, git_env, scratch_repo
from lib import hygiene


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


if __name__ == "__main__":
    unittest.main()
