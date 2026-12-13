#!/usr/bin/env python3
"""The audit's overlap screen: lists each test whose every covered line is also covered by some
other test, so the audit can merge or cut it.

Usage:
    overlap.py MODULE          # e.g. tests/test_maintain.py; prints one `FILE::Class.test` row per listed test, then the count
    overlap.py --map MODULE    # prints `test<TAB>FILE::Class.test<TAB>modules it covers`, then `module<TAB>file<TAB>test lines<TAB>code lines`
Each test runs alone under sys.settrace. A covered line is one a non-test file in the module's git repo runs.
A test that covers no such line is never listed. It edits nothing and exits 0 on a finished run.
"""

import importlib.util
import inspect
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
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

    suite = unittest.TestSuite([test])
    result = unittest.TestResult()
    sys.settrace(tracer)
    try:
        suite.run(result)  # a suite runs setUpModule and setUpClass, which a bare case does not
    finally:
        sys.settrace(None)
    for case, trace in result.errors:
        print(f"error\t{case.id()}\t{trace.strip().splitlines()[-1]}", file=sys.stderr)
    return set() if result.errors else seen  # an errored test is printed and never judged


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
    with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
        module, root, tests = load(path)
        seen = {t: covered(t, root) for t in tests}
    by_test, by_file = {}, {}
    for t in tests:
        files = sorted({f for f, _ in seen[t]})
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


if __name__ == "__main__":
    sys.exit(main(sys.argv))
