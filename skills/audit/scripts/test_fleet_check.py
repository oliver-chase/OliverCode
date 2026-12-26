"""Behaviour tests for fleet_check.py: the voice pass runs against a scratch repo."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import scratch_repo  # noqa: E402
import fleet_check  # noqa: E402

REAL_VOICE_CONFIGURED = fleet_check.voice_configured  # setUpModule mocks the name for the other tests


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = fleet_check.main(list(argv))
    return code, out.getvalue()


def setUpModule():
    patcher = mock.patch.object(fleet_check, "voice_configured", return_value=True)  # the voice scan needs a voice file, which a clean home lacks; test_the_scan_is_skipped covers its absence
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class Voice(unittest.TestCase):
    def test_the_scan_is_skipped_when_no_voice_file_is_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = scratch_repo(tmp, files={"A.md": "It is a guide, not a rule.\n"})
            with mock.patch.object(fleet_check, "voice_configured", return_value=False):
                code, out = run(str(repo))
            self.assertEqual(code, 0)
            self.assertIn("voice: skipped, no voice file is configured", out)

    def test_voice_configured_is_true_for_a_repo_with_docs_voice_or_a_named_or_home_voice_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".claude").mkdir()
            repo = home / "repo"
            (repo / "docs").mkdir(parents=True)
            gone = str(home / "gone.md")
            with mock.patch.dict(os.environ, {"HOME": tmp, "OLIVERCODE_VOICE_FILE": gone}, clear=True), \
                    mock.patch.object(fleet_check, "load_local", return_value={"voiceFile": gone}):
                self.assertFalse(REAL_VOICE_CONFIGURED(str(repo)))
                (repo / "docs" / "VOICE.md").write_text("x\n")
                self.assertTrue(REAL_VOICE_CONFIGURED(str(repo)))
                (repo / "docs" / "VOICE.md").unlink()
                (home / ".claude" / "VOICE.md").write_text("x\n")
                self.assertTrue(REAL_VOICE_CONFIGURED(str(repo)))

    def test_names_the_file_and_line_of_each_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = scratch_repo(tmp, files={"docs/A.md": "# Title\n\nIt is fast, not slow, but steady.\n- ends with a period.\n- fine\n"
                                   "\n```\nnot this, but that.\n```\n",
                                   "docs/T.py": "def test_reads_instead_of_writes(self):\n# reads the cache, not the disk\n"
                                   "def test_reads_the_cache(self):\n# Reads The Cache\n"})
            code, out = run(str(repo))
            self.assertEqual(code, 1)
            self.assertIn("docs/A.md:3: contrast framing", out)
            self.assertIn("docs/A.md:4", out)
            self.assertNotIn("docs/A.md:8", out)
            self.assertNotIn("docs/A.md:5", out)
            # a test name with _instead_of_ and a Python comment are not reader text
            self.assertNotIn("docs/T.py", out)

    def test_a_quoted_phrase_list_is_not_contrast_framing(self):
        # (text, lines flagged, lines not flagged): a quoted list is skipped; ", not a ...", "not X but Y" without a comma
        # and "and not the ..." are flagged.
        cases = (
            ('Never use "not X, but Y" or "rather than" here.\nIt is fast rather than slow.\n', ["A.md:2: contrast framing"], ["A.md:1"]),
            ("It is a guide, not a rule.\nIt is not slow but fast.\nIt is fine.\n",
             ["A.md:1: contrast framing", "A.md:2: contrast framing"], ["A.md:3"]),
            ("It reads the scopes and not the remote URL.\nIt runs and nothing else.\n", ["A.md:1: contrast framing"], ["A.md:2"]),
        )
        for text, flagged, clean in cases:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                _, out = run(str(scratch_repo(tmp, files={"A.md": text})))
                for line in flagged:
                    self.assertIn(line, out)
                for line in clean:
                    self.assertNotIn(line, out)

    def test_flags_title_case_headings_and_curly_quotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = scratch_repo(tmp, files={"A.md": "## How The Gates Work\n\nA “quote” here\n\n## How the gates work\n"})
            _, out = run(str(repo))
            self.assertIn("A.md:1: Title Case heading", out)
            self.assertIn("A.md:3: curly quotes", out)
            self.assertNotIn("A.md:5", out)

    def test_a_title_that_spells_the_repo_name_is_a_proper_noun(self):
        with tempfile.TemporaryDirectory() as tmp:
            named = scratch_repo(Path(tmp) / "sample-planning-tool", files={"A.md": "# Sample Planning Tool\n\n## How The Gates Work\n"})
            _, out = run(str(named))
            self.assertNotIn("A.md:1", out)
            self.assertIn("A.md:3: Title Case heading", out)

    def test_clean_text_reports_no_violations(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = scratch_repo(tmp, files={"A.md": "## Sentence case\n\n- a bullet\n"})
            _, out = run(str(repo))
            self.assertIn("voice: no violations found", out)
