import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import scratch_repo, temp_dir

import change_check


class ChangeCheckTest(unittest.TestCase):
    def test_second_copies_repeats_long_comments_and_dangling_calls_are_named(self):
        line = "total = sum(values) / len(values)  # mean\n"
        root = scratch_repo(temp_dir(self), files={"m.py": line, "a.py": "def mean(v):\n    pass\ndef _hid():\n    pass\ndef __init__():\n    pass\n",
                         "b.py": "def old():\n    pass\nold()\n", "s.py": "a = 1\nb = 2\nc = 3\n"})
        (root / "b.py").write_text("def mean(v):\n    pass\nold()\n")
        (root / "c.py").write_text("def _hid():\n    pass\ndef __init__():\n    pass\n")
        (root / "n.py").write_text("# one\n# two\n# three\n" + line)
        (root / "s.py").write_text("# x\na = 1\n# y\nb = 2\n# z\nc = 3\n")
        rows = change_check.change_rows(root)
        self.assertNotIn(("comment", "s.py", "3 lines"), rows)
        for row in (("duplicate", "mean", "a.py", "b.py"), ("still called", "old", "b.py"),
                    ("duplicate", "_hid", "a.py", "c.py"), ("repeated", "n.py", line.strip()), ("comment", "n.py", "3 lines")):
            self.assertIn(row, rows)


if __name__ == "__main__":
    unittest.main()
