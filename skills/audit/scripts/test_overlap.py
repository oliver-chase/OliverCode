#!/usr/bin/env python3
"""The audit's overlap screen: lists each test whose covered lines every other test also covers, so the audit can merge or cut it.

Usage:
    test_overlap.py MODULE          # e.g. tests/test_maintain.py; prints one `FILE::Class.test` row per listed test, then the count
    test_overlap.py --map MODULE    # prints `test<TAB>FILE::Class.test<TAB>modules it covers`, then `module<TAB>file<TAB>test lines<TAB>code lines`
Each test runs alone under sys.settrace. A covered line is one a non-test file in the module's git repo runs.
A test that covers no such line is never listed. It edits nothing and exits 0 on a finished run.
"""

import contextlib
import importlib.util
import inspect
import io
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path


def covered(test, root):
    """The (file, line) pairs the test's run reaches in non-test files under root."""
    seen = set()
    # shortcut: code run in a subprocess is not traced, so a test that reaches code only through one shows no lines, upgrade to sys.monitoring with the child's coverage file

    def local(frame, event, arg):
        if event == "line":
            seen.add((frame.f_code.co_filename, frame.f_lineno))
        return local

    def tracer(frame, event, arg):
        name = frame.f_code.co_filename
        return local if name.startswith(root) and not Path(name).name.startswith("test_") else None

    sys.settrace(tracer)
    try:
        test.run(unittest.TestResult())
    finally:
        sys.settrace(None)
    return seen


def cases(suite):
    """The TestCase objects in a suite, nested suites flattened."""
    for item in suite:
        yield from cases(item) if isinstance(item, unittest.TestSuite) else [item]


def load(path):
    """(test module, git root, its test cases) of one test file."""
    path = Path(path).resolve()
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    return module, root, list(cases(unittest.TestLoader().loadTestsFromModule(module)))


def coverage_map(path):
    """({test id: files it covers}, {file: [test lines, code lines]}) for one test file. Test lines sum the covering tests' own lines."""
    module, root, tests = load(path)
    by_test, by_file = {}, {}
    for t in tests:
        files = sorted({f for f, _ in covered(t, root)})
        if not files:
            continue
        by_test[t.id()] = files
        method = getattr(t, t._testMethodName)
        size = len(inspect.getsourcelines(method)[0])
        for f in files:
            if f not in by_file:
                by_file[f] = [0, sum(1 for l in Path(f).read_text(errors="replace").splitlines() if l.strip())]
            by_file[f][0] += size
    return by_test, by_file


def main(argv):
    show_map = argv[1:2] == ["--map"]
    if len(argv) != 2 + show_map:
        print(__doc__)
        return 2
    if show_map:
        by_test, by_file = coverage_map(argv[2])
        for name, files in by_test.items():
            print("test", f"{argv[2]}::{name.split('.', 1)[1]}", ",".join(files), sep="\t")
        for f, (test_lines, code_lines) in by_file.items():
            print("module", f, test_lines, code_lines, sep="\t")
        return 0
    module, root, tests = load(argv[1])
    lines = {t.id(): covered(t, root) for t in tests}
    lines = {name: seen for name, seen in lines.items() if seen}
    shared = Counter(line for seen in lines.values() for line in seen)
    listed = [name for name, seen in lines.items() if all(shared[line] > 1 for line in seen)]
    for name in listed:
        print(f"{argv[1]}::{name[len(module.__name__) + 1:]}")
    print(f"{len(listed)} of {len(lines)} tests reaching code have no unique line")
    return 0


class ScreenTest(unittest.TestCase):
    def test_lists_only_tests_whose_lines_are_all_shared(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "helper_mod.py").write_text("def f(x):\n    return x + 1\n\n\ndef g():\n    return 2\n")
            (root / "test_pair.py").write_text(
                "import unittest\nimport helper_mod\n\n\nclass Pair(unittest.TestCase):\n"
                "    def test_a(self):\n        helper_mod.f(1)\n\n"
                "    def test_b(self):\n        helper_mod.f(2)\n\n"
                "    def test_c(self):\n        helper_mod.g()\n")
            path = str(root / "test_pair.py")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["overlap", path]), 0)
            mapped = io.StringIO()
            with contextlib.redirect_stdout(mapped):
                self.assertEqual(main(["overlap", "--map", path]), 0)
        self.assertEqual(out.getvalue().splitlines(), [
            f"{path}::Pair.test_a", f"{path}::Pair.test_b", "2 of 3 tests reaching code have no unique line"])
        rows = [l.split("\t") for l in mapped.getvalue().splitlines()]
        self.assertEqual(["test", f"{path}::Pair.test_c", str(root / "helper_mod.py")], rows[2])
        self.assertEqual(["module", str(root / "helper_mod.py"), "6", "4"], rows[3])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
