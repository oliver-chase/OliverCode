import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import commit_paths, git, scratch_repo, temp_dir, write_files

import audit_ledger


def commit(root, files):
    write_files(root, files)
    commit_paths(root, "c")


def pending_listing(root, *args):
    """What `audit_ledger.py ROOT ARGS` prints."""
    import contextlib, io
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        audit_ledger.main(["audit_ledger.py", str(root), *args])
    return out.getvalue()


class LedgerTest(unittest.TestCase):
    def test_a_run_line_records_the_date_and_finding_count_and_survives_later_marks(self):
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n", "b.py": "y = 2\n"})
        audit_ledger.mark(root, ["a.py"], findings=3, today="2026-11-19")
        commit(root, {"a.py": "x = 2\n"})
        audit_ledger.mark(root, ["a.py", "b.py"])
        audit_ledger.mark(root, ["b.py"], findings=0, today="2026-11-20")
        self.assertEqual(audit_ledger.run_lines(root), ["# run 2026-11-19 findings 3 files 1", "# run 2026-11-20 findings 0 files 1"])
        self.assertEqual(audit_ledger.pending(root), [])
        listing = root / "read.txt"
        listing.write_text("a.py\n")
        self.assertEqual(audit_ledger.main(["audit_ledger.py", str(root), "--mark", str(listing), "--findings", "2"]), 0)
        self.assertEqual(len(audit_ledger.run_lines(root)), 3)
        with self.assertRaises(audit_ledger.GitError):  # a git fault is never read as nothing pending
            audit_ledger.pending(temp_dir(self))

    def test_a_non_ascii_path_is_listed_and_marked_by_its_real_name(self):
        name = "AI\u2019s plan \u2014 v2.md"
        root = scratch_repo(temp_dir(self), files={name: "x\n"})
        self.assertEqual(audit_ledger.pending(root), [name])
        self.assertEqual(audit_ledger.mark(root, [name]), 1)
        self.assertEqual(audit_ledger.pending(root), [])

    def test_a_changed_and_a_new_file_are_pending_and_an_untouched_file_is_not(self):
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n", "b.py": "y = 2\n"})
        audit_ledger.mark(root, list(audit_ledger.blobs(root)))
        commit(root, {"a.py": "x = 2\n", "c.py": "z = 3\n"})
        self.assertEqual(audit_ledger.pending(root), ["a.py", "c.py"])
        self.assertEqual(audit_ledger.pending(root, everything=True), ["a.py", "b.py", "c.py"])  # --all ignores the ledger

    def test_marking_only_some_files_leaves_the_rest_pending(self):
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n", "b.py": "y = 2\n"})
        self.assertEqual(1, audit_ledger.mark(root, ["a.py", "gone.py"]))  # only a path at HEAD is recorded and counted
        self.assertEqual(audit_ledger.pending(root), ["b.py"])

    def test_an_uncommitted_change_is_refused_and_a_committed_file_is_marked(self):
        import contextlib, io
        root = scratch_repo(temp_dir(self), files={"edited.py": "x = 1\n", "kept.py": "y = 2\n"})
        (root / "edited.py").write_text("x = 2\n")
        listing = temp_dir(self) / "read.txt"
        listing.write_text("edited.py\nkept.py\n")
        argv = ["audit_ledger.py", str(root), "--mark", str(listing)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            refused = audit_ledger.main(argv)
        self.assertEqual(refused, 1)
        self.assertIn("edited.py: commit it first, then mark", out.getvalue())
        self.assertEqual(audit_ledger.pending(root), ["edited.py"])  # kept.py was marked, edited.py was not
        commit(root, {"edited.py": "x = 2\n"})
        with contextlib.redirect_stdout(out):
            self.assertEqual(audit_ledger.main(argv), 0)
        self.assertEqual(audit_ledger.pending(root), [])

    def test_marking_fifty_files_with_one_uncommitted_asks_git_for_the_changes_at_most_twice_and_names_that_file(self):
        names = [f"f{n}.py" for n in range(50)]
        root = scratch_repo(temp_dir(self), files={n: "x = 1\n" for n in names})
        write_files(root, {"f7.py": "x = 2\n"})
        paths_file = root / "paths.txt"
        paths_file.write_text("\n".join(names) + "\n")
        with patch.object(audit_ledger, "git", wraps=audit_ledger.git) as git_calls:
            out = pending_listing(root, "--mark", str(paths_file))
        changes = [c for c in git_calls.call_args_list if "diff" in c.args]
        self.assertLessEqual(len(changes), 2)
        self.assertEqual(["f7.py: commit it first, then mark"], [l for l in out.splitlines() if "commit it first" in l])

    def test_mark_reads_a_file_list_whose_paths_hold_spaces(self):
        import contextlib, io
        root = scratch_repo(temp_dir(self), files={"01 - Skills/a/SKILL.md": "x\n", "b.py": "y = 2\n"})
        listing = root / "read.txt"
        listing.write_text("01 - Skills/a/SKILL.md\n")
        with contextlib.redirect_stdout(io.StringIO()):
            audit_ledger.main(["audit_ledger.py", str(root), "--mark", str(listing)])
        self.assertEqual(audit_ledger.pending(root), ["b.py"])

    def test_a_file_deleted_from_head_is_named_as_gone_and_not_pending_and_leaves_the_ledger(self):
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n", "b.py": "y = 2\n"})
        audit_ledger.mark(root, list(audit_ledger.blobs(root)))
        git(root, "rm", "-q", "b.py")
        git(root, "commit", "-qm", "rm")
        self.assertEqual(audit_ledger.gone(root), ["b.py"])
        self.assertEqual(audit_ledger.pending(root), [])
        audit_ledger.mark(root, [])
        self.assertNotIn("b.py", audit_ledger.read_ledger(root))

    def test_a_file_no_reader_can_read_is_left_out_of_pending_and_named(self):
        cases = {"icon.icns": (b"\0\x01", "binary"), "library.min.js": (b"var a=1;\n", "minified"),
                 "notes.py": (b"x = 1\n", None), "page.js": (b"x" * 200000 + b"\n", None)}
        for name, (body, reason) in cases.items():
            with self.subTest(file=name):
                root = scratch_repo(temp_dir(self))
                (root / name).write_bytes(body)
                commit_paths(root, "c")
                self.assertEqual(audit_ledger.pending(root), [] if reason else [name])
                self.assertEqual(f"left out: {name} ({reason})" in pending_listing(root, "--pending"), reason is not None)

    def test_batches_split_the_pending_files_and_cover_each_exactly_once(self):
        root = scratch_repo(temp_dir(self), files={"a/1.py": "x\n" * 2, "a/2.py": "x\n" * 2, "b/3.py": "x\n" * 2, "c/big.py": "x\n" * 9})
        (root / "d").mkdir()
        (root / "d" / "icon.icns").write_bytes(b"\0")
        (root / "d" / "library.min.js").write_text("var a=1;\n")
        commit_paths(root, "c")
        audit_ledger.mark(root, ["a/1.py"])
        found = audit_ledger.batches(root, 4)
        self.assertEqual(found, [(["a/2.py", "b/3.py"], 4), (["c/big.py"], 9)])
        self.assertEqual(sorted(p for b, _ in found for p in b), audit_ledger.pending(root))
        self.assertTrue(pending_listing(root, "--batches", "3000").splitlines()[-1].endswith("; left out: d/icon.icns (binary), d/library.min.js (minified)"))

    def test_an_earlier_record_of_a_file_now_left_out_does_not_call_it_gone(self):
        root = scratch_repo(temp_dir(self), files={"library.min.js": "var a=1;\n", "b.py": "y = 2\n"})
        audit_ledger.mark(root, ["library.min.js", "b.py"])
        self.assertEqual(audit_ledger.gone(root), [])
        self.assertEqual(audit_ledger.pending(root), [])
        self.assertNotIn("gone since the audit", pending_listing(root, "--pending"))

    def test_a_run_from_a_linked_worktree_writes_the_ledger_there_and_leaves_the_target_clean(self):
        import os
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n"})
        wt = temp_dir(self) / "story"
        git(root, "worktree", "add", "-q", "-b", "story", str(wt))
        before = os.getcwd()
        os.chdir(wt)
        try:
            audit_ledger.mark(root, ["a.py"], findings=0, today="2026-12-01")
        finally:
            os.chdir(before)
        self.assertTrue((wt / audit_ledger.LEDGER).is_file())
        self.assertFalse((root / audit_ledger.LEDGER).exists())
        status = git(root, "status", "--porcelain").stdout
        self.assertEqual(status, "")

    def test_a_story_worktree_marked_from_the_installed_checkouts_folder_keeps_its_own_record(self):
        import os
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n"})
        wt = temp_dir(self) / "story"
        git(root, "worktree", "add", "-q", "-b", "story", str(wt))
        before = os.getcwd()
        os.chdir(root)  # the drain starts in the installed checkout
        try:
            audit_ledger.mark(wt, ["a.py"])
        finally:
            os.chdir(before)
        self.assertEqual(([], False), (audit_ledger.pending(wt), (root / audit_ledger.LEDGER).exists()))
        self.assertTrue((wt / audit_ledger.LEDGER).is_file())

    def test_a_rejected_claim_is_reported_until_the_file_changes_and_survives_marks(self):
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n", "b.py": "y = 2\n"})
        self.assertTrue(audit_ledger.reject(root, "a.py", "Wrong count!"))
        audit_ledger.mark(root, ["a.py", "b.py"])
        self.assertIn("rejected earlier", audit_ledger.earlier_rejection(root, "a.py", "wrong  count"))
        self.assertIsNone(audit_ledger.earlier_rejection(root, "b.py", "wrong count"))
        self.assertEqual(audit_ledger.pending(root), [])
        commit(root, {"a.py": "x = 2\n"})
        self.assertIsNone(audit_ledger.earlier_rejection(root, "a.py", "wrong count"))
        audit_ledger.mark(root, ["a.py"])
        self.assertEqual(audit_ledger.rejections(root), [])
