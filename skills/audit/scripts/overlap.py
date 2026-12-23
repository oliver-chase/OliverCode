#!/usr/bin/env python3
"""The audit's overlap screen: breaks the code and lists each test whose every caught break a kept test also catches.

Usage:
    overlap.py MODULE          # e.g. tests/test_maintain.py; prints `FILE::Class.test<TAB>covered by FILE::Class.kept` per spare test, then the sizes
    overlap.py --map MODULE    # prints `test<TAB>FILE::Class.test<TAB>modules it covers`, then `module<TAB>file<TAB>test lines<TAB>code lines`
    overlap.py --story MODULE  # prints a story body with spare tests and their covers, for filing in a story
Each test runs alone under sys.settrace to find the functions of non-test files in the module's git repo it reaches.
Each such function is then emptied in a scratch copy and the tests that reach it run against it. A test that
catches no break, errors before any break, or is named for lost work, a secret or spend is kept. Breaks run only
while load_guard.py allows mutations. Each file's tests first run once unbroken in the scratch copy, and a test that fails there is kept and catches no break.
Above a tenth of the file erroring it reports no result (exit 1).
It edits nothing in the repo and exits 0 on a finished run.
"""

import ast
import concurrent.futures
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from load_guard import advice

HARM = re.compile(r"secret|token|credential|leak|spend|budget|cost|limit|refus|lost|loss|unmerged|uncommitted|keep|kept|never|restores|left_alone|saved|cap|nothing", re.I)
BREAK_SECONDS = 300


def covered(test, root):
    """The (file, line) pairs the test's run reaches in non-test files under root, or None when it errors or fails."""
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
    for case, trace in result.errors + result.failures:
        print(f"error\t{case.id()}\t{trace.strip().splitlines()[-1]}", file=sys.stderr)
    return None if result.errors or result.failures else seen  # an errored test is printed and never judged


def cases(suite):
    """The TestCase objects in a suite, nested suites flattened."""
    for item in suite:
        yield from cases(item) if isinstance(item, unittest.TestSuite) else [item]


def load(path):
    """(test module, git root, its test cases) of one test file."""
    path = Path(path).resolve()
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = sys.modules[path.stem] = importlib.util.module_from_spec(spec)  # unittest finds setUpModule through sys.modules
    spec.loader.exec_module(module)
    root = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    return module, root, list(cases(unittest.TestLoader().loadTestsFromModule(module)))


def coverage_map(path):
    """({test id: files it covers}, {file: [test lines, code lines]}) for one test file. Test lines sum the covering tests' own lines."""
    with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
        module, root, tests = load(path)
        seen = {t: covered(t, root) or set() for t in tests}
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


def breaks(seen):
    """The (file, first body line, last line, indent) of the innermost def holding each seen line."""
    found = set()
    for path in {f for f, _ in seen}:
        defs = [n for n in ast.walk(ast.parse(Path(path).read_text())) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.body[0].lineno > n.lineno]
        for _, line in (p for p in seen if p[0] == path):
            inside = [n for n in defs if n.body[0].lineno <= line <= n.end_lineno]
            if inside:
                n = max(inside, key=lambda n: n.lineno)
                found.add((path, n.body[0].lineno, n.end_lineno, n.body[0].col_offset))
    return found


def failing(run, ids):
    """The ids that fail or error in a finished unittest run, every one when the module no longer loads."""
    failed = set(re.findall(r"^(?:FAIL|ERROR): \S+ \(([\w.]+)\)", run.stderr, re.M))
    if run.returncode and not failed:
        return set(ids)
    return {i for i in ids if any(i == f or i.startswith(f + ".") for f in failed)}


def run_tests(scratch, root, test_file, names, timeout=BREAK_SECONDS):
    """The finished unittest run of `names` in the scratch copy's folder for test_file, or None when it hangs."""
    try:
        # No .pyc: a break of the same size inside one mtime second would reuse the stale copy (#3472).
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.Popen([sys.executable, "-m", "unittest", *names], cwd=Path(scratch, Path(test_file).resolve().parent.relative_to(root)),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=os.setsid, env=env)
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        pgid = os.getpgid(proc.pid)
        try:
            os.killpg(pgid, 15)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(pgid, 9)
                proc.wait()
        except (ProcessLookupError, OSError):
            pass
        return None


def unbroken(scratch, root, test_file, ids):
    """The (ids that fail in the unbroken scratch copy, duration in seconds). Keeps all ids if it hangs."""
    start = time.time()
    run = run_tests(scratch, root, test_file, [Path(test_file).stem])
    duration = time.time() - start
    if run is None:
        return set(ids), duration  # shortcut: a file that hangs unbroken keeps every test, upgrade when a real file hangs
    return failing(run, ids), duration


def run_break(scratch, root, test_file, cut, ids, timeout=BREAK_SECONDS):
    """The ids of the tests that fail while the function `cut` is emptied in the scratch copy."""
    path, first, last, indent = cut
    target = Path(scratch, Path(path).relative_to(root))
    original = target.read_text()
    lines = original.splitlines(keepends=True)
    target.write_text("".join(lines[:first - 1]) + " " * indent + 'raise RuntimeError("overlap break")\n' + "".join(lines[last:]))
    try:
        run = run_tests(scratch, root, test_file, ids, timeout=timeout)
    finally:
        target.write_text(original)
    if run is None:
        return set()  # shortcut: a break that hangs counts as caught by none, upgrade when hangs show up in real runs
    return failing(run, ids)


def _run_break_worker(worker_id, scratch_base, root, path, files_to_copy, breaks_to_run, every, results_lock, results_file, timeout):
    """Worker function to run breaks in parallel. Returns list of (cut, hit_ids) tuples."""
    worker_scratch = scratch_base / f"w{worker_id}"
    worker_scratch.mkdir(parents=True, exist_ok=True)

    for f in files_to_copy:
        src = Path(root, f)
        if src.is_file():
            (worker_scratch / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, worker_scratch / f)

    results_local = []
    for cut in breaks_to_run:
        ids = [i for i, seen in every.items() if any(f == cut[0] and cut[1] <= n <= cut[2] for f, n in seen)]
        hit = sorted(run_break(str(worker_scratch), root, path, cut, ids, timeout=timeout))
        results_local.append((cut, hit))
        with results_lock:
            with open(results_file, "a") as out:
                out.write(json.dumps([cut, hit]) + "\n")

    return results_local


def screen(path):
    """(rows, report) for one test file: each spare test with the kept test that covers it, or None with a reason."""
    load_avg, cores = os.getloadavg()[0], os.cpu_count() or 1
    if not advice(load_avg, cores)[1]:
        return None, "no result: load_guard.py does not allow mutations now"

    available_cores = max(1, cores - int(load_avg))

    with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
        module, root, tests = load(path)
        reached = {t.id(): covered(t, root) for t in tests}
        errored = [i for i, seen in reached.items() if seen is None]
        if len(errored) * 10 > len(tests):
            return None, f"no result: {len(errored)} of {len(tests)} tests error before any break"
        sizes = {t.id(): len(inspect.getsourcelines(getattr(t, t._testMethodName))[0]) for t in tests}
        harm = {t.id() for t in tests if HARM.search(t._testMethodName + (getattr(t, t._testMethodName).__doc__ or ""))}
        caught = {i: set() for i in reached}
        scratch = Path(tempfile.gettempdir(), "overlap-" + hashlib.sha1(subprocess.run(
            ["git", "-C", root, "diff", "HEAD"], capture_output=True, text=True).stdout.encode() + f"{path}{subprocess.run(['git', '-C', root, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout}".encode()).hexdigest()[:12])
        results = scratch / "results.jsonl"
        done = {}
        if results.is_file():
            for line in results.read_text().splitlines():
                cut, hit = json.loads(line)
                done[tuple(cut)] = hit

        scratch.mkdir(parents=True, exist_ok=True)
        files_to_copy = [f for f in subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, text=True).stdout.split("\0")[:-1]
                         if Path(root, f).is_file()]
        for f in files_to_copy:
            (scratch / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(root, f), scratch / f)

        seen_ids = [i for i in reached if reached[i]]
        broken, unbroken_time = unbroken(scratch, root, path, seen_ids)
        break_timeout = max(BREAK_SECONDS, int(unbroken_time * 1.5))
        every = {i: reached[i] for i in seen_ids if i not in broken}

        candidate_every = {i: lines for i, lines in every.items() if any(lines <= every[o] for o in every if o != i)}
        breaks_to_cover = set().union(*candidate_every.values()) if candidate_every else set()
        all_breaks = sorted(breaks(breaks_to_cover))
        breaks_to_run = [cut for cut in all_breaks if cut not in done]

        results_lock = threading.Lock()
        with concurrent.futures.ThreadPoolExecutor(max_workers=available_cores) as executor:
            futures = {}
            for worker_id in range(available_cores):
                start = worker_id * len(breaks_to_run) // available_cores
                end = (worker_id + 1) * len(breaks_to_run) // available_cores
                work = breaks_to_run[start:end]
                if work:
                    future = executor.submit(_run_break_worker, worker_id, scratch, root, path, files_to_copy, work, every, results_lock, str(results), break_timeout)
                    futures[future] = worker_id

            for future in concurrent.futures.as_completed(futures):
                worker_results = future.result()
                for cut, hit in worker_results:
                    done[cut] = hit

        for cut in all_breaks:
            for i in done[cut]:
                caught[i].add(cut)

        for worker_id in range(available_cores):
            worker_scratch = scratch / f"w{worker_id}"
            if worker_scratch.exists():
                shutil.rmtree(worker_scratch)
        shutil.rmtree(scratch)

    spare = []
    for i in sorted((i for i in candidate_every if caught[i] and i not in harm), key=lambda i: len(caught[i])):
        if all(any(b in caught[o] for o in caught if o != i and o not in spare) for b in caught[i]):
            spare.append(i)
    kept = {i for i in reached if i not in spare}
    cover = {}
    for i in spare:
        left, cover[i] = set(caught[i]), []
        while left:
            best = max((o for o in kept if caught[o] & left), key=lambda o: len(caught[o] & left))
            cover[i].append(best)
            left -= caught[best]
    name = lambda i: f"{path}::{i[len(module.__name__) + 1:]}"
    rows = [f"{name(i)}\tcovered by {', '.join(name(o) for o in cover[i])}" for i in spare]
    lines = sum(sizes.values())
    after = lines - sum(sizes[i] for i in spare)
    rows.append(f"tests {len(tests)} to {len(tests) - len(spare)}, test lines {lines} to {after}, {100 * (lines - after) // max(lines, 1)}% removed; "
                f"{len(errored)} erroring tests kept, {len(broken)} failing unbroken")
    return rows, None


def main(argv):
    show_map = argv[1:2] == ["--map"]
    story_mode = argv[1:2] == ["--story"]
    if show_map or story_mode:
        if len(argv) != 3:
            print(__doc__)
            return 2
    else:
        if len(argv) != 2:
            print(__doc__)
            return 2
    if show_map:
        by_test, by_file = coverage_map(argv[2])
        for name, files in by_test.items():
            print("test", f"{argv[2]}::{name.split('.', 1)[1]}", ",".join(files), sep="\t")
        for f, (test_lines, code_lines) in by_file.items():
            print("module", f, test_lines, code_lines, sep="\t")
        return 0
    if story_mode:
        rows, why = screen(argv[2])
        if why:
            print(why)
            return 1
        if len(rows) == 1:
            print("no spare tests")
            return 0
        path = argv[2]
        spare_tests = []
        kept_tests = set()
        for row in rows[:-1]:
            spare_full, covers = row.split("\t")
            spare_name = spare_full.split("::")[-1]
            spare_tests.append(spare_name)
            covers_list = covers.replace("covered by ", "").split(", ")
            for cover in covers_list:
                full_name = cover.split("::")[-1]
                method_name = full_name.split(".")[-1]
                kept_tests.add(method_name)
        kept_pattern = "|".join(sorted(kept_tests))
        body = "## Summary\n\nRemove spare tests that every break keeps as covered. Each row is a spare test and the kept test that covers all its breaks.\n\n"
        body += "| Spare test | Covered by |\n"
        body += "|---|---|\n"
        for row in rows[:-1]:
            spare, covers = row.split("\t")
            body += f"| {spare.split(':')[-1]} | {covers.replace('covered by ', '')} |\n"
        body += f"\n{rows[-1]}\n\n"
        body += "## Steps\n\n"
        body += "1. Read each pair above: the spare test and its kept cover. Keep the spare test only if it guards a refusal, secret, spend, lost work, or a gate its name does not show.\n"
        body += "2. Remove each other spare test.\n"
        body += "3. Delete any class or helper the removals leave empty.\n\n"
        body += "## Then\n\n"
        body += f"Then `grep -c -E 'def ({kept_pattern})\\(' {path}` prints {len(kept_tests)}.\n"
        body += f"\nFiles area: {path}\n"
        print(body)
        return 0
    rows, why = screen(argv[1])
    print(why or "\n".join(rows))
    return 1 if why else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
