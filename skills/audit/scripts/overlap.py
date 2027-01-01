#!/usr/bin/env python3
"""The audit's overlap screen: breaks the code and lists each test whose every caught break a kept test also catches.

Usage:
    overlap.py MODULE          # e.g. tests/test_maintain.py; prints `FILE::Class.test<TAB>covered by FILE::Class.kept` per spare test, then the sizes
    overlap.py --map MODULE    # prints `test<TAB>FILE::Class.test<TAB>modules it covers`, then `module<TAB>file<TAB>test lines<TAB>code lines`
    overlap.py --story MODULE  # prints a story body with spare tests and their covers, for filing in a story
Each test runs alone under sys.settrace to find the functions of non-test files in the module's git repo it reaches.
Each such function is then emptied in a scratch copy and the tests that reach it run against it. A test that
catches no break, errors before any break, or is named for lost work, a secret or spend is kept. A test that survives
that pass is judged again line by line: each line it reaches loses its statement, has a comparison flipped, nudged or made always true, or has its
returned value altered, one break at a time. It is listed only when it catches one and the kept tests catch each one it catches.
A test that runs a child process in the repo is kept and counted as not judged. Breaks run only
while load_guard.py allows mutations. Each file's tests first run once unbroken in the scratch copy, and a test that fails there is kept and catches no break.
Above a tenth of the file erroring it reports no result (exit 1).
Before it starts it removes the overlap- scratch folders and result files that no run has changed for a day, as a killed run leaves them.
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
import signal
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
STALE_SECONDS = 86400  # a scratch folder or result file no run has changed for this long is a killed run's leftover
SCRATCH = re.compile(r"overlap-[0-9a-f]{12}(\.jsonl)?")  # the names screen gives its scratch folder and its result file


def covered(test, root, children=None):
    """The (file, line) pairs the test's run reaches in non-test files under root, or None when it errors or fails. A test that starts a child process in root is added to `children`."""
    seen = set()
    # shortcut: only subprocess.Popen is watched, so os.system and exec go unseen, upgrade to sys.monitoring with the child's coverage file

    def local(frame, event, arg):
        if event == "line":
            seen.add((frame.f_code.co_filename, frame.f_lineno))
        return local

    def tracer(frame, event, arg):
        name = frame.f_code.co_filename
        return local if name.startswith(root) and not Path(name).name.startswith("test_") else None

    suite = unittest.TestSuite([test])
    result = unittest.TestResult()
    real_popen = subprocess.Popen
    started = []

    def spawn(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        started.append(child)
        return child

    with mock.patch("subprocess.Popen", side_effect=spawn) as popen:
        sys.settrace(tracer)
        try:
            suite.run(result)  # a suite runs setUpModule and setUpClass, which a bare case does not
        finally:
            sys.settrace(None)
    for child in started:  # a child the test left running would outlive the screen and hold its output open
        if child.poll() is None:
            child.kill()  # shortcut: kills the direct child only, upgrade to a process group when a test starts grandchildren
            child.wait()
    for call in popen.call_args_list:
        args = call.args[0] if call.args else call.kwargs.get("args", ())
        argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
        if children is not None and any(root in os.fsdecode(a) for a in [*argv, call.kwargs.get("cwd") or ""]):
            children.add(test.id())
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


def choose(order, caught):
    """The tests of `order` whose every caught break another test outside the chosen ones also catches."""
    spare = []
    for i in order:
        if all(any(b in caught[o] for o in caught if o != i and o not in spare) for b in caught[i]):
            spare.append(i)
    return spare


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
        # The child's own alarm ends it a few seconds after the limit, even when the screen is killed and cannot stop it.
        alarm = int(timeout) + 3
        with tempfile.TemporaryFile("w+") as err:  # a file, because a child the tests left running would hold a pipe open
            proc = subprocess.Popen([sys.executable, "-m", "unittest", *names], cwd=Path(scratch, Path(test_file).resolve().parent.relative_to(root)),
                                   stdout=subprocess.DEVNULL, stderr=err, preexec_fn=lambda: (os.setsid(), signal.alarm(alarm)), env=env)
            proc.wait(timeout=timeout)
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # ends any child the tests left running
            except OSError:
                pass  # no child was left
            err.seek(0)
            return subprocess.CompletedProcess(proc.args, proc.returncode, "", err.read())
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


def run_source(scratch, root, test_file, path, text, ids, timeout):
    """The ids of the tests that fail while `path` holds `text` in the scratch copy."""
    target = Path(scratch, Path(path).relative_to(root))
    original = target.read_text()
    target.write_text(text)
    try:
        run = run_tests(scratch, root, test_file, ids, timeout=timeout)
    finally:
        target.write_text(original)
    if run is None:
        return set()  # shortcut: a break that hangs counts as caught by none, upgrade when hangs show up in real runs
    return failing(run, ids)


def run_break(scratch, root, test_file, cut, ids, timeout=BREAK_SECONDS):
    """The ids of the tests that fail while the function `cut` is emptied in the scratch copy."""
    path, first, last, indent = cut
    lines = Path(path).read_text().splitlines(keepends=True)
    text = "".join(lines[:first - 1]) + " " * indent + 'raise RuntimeError("overlap break")\n' + "".join(lines[last:])
    return run_source(scratch, root, test_file, path, text, ids, timeout)


FLIP = {ast.Eq: (ast.NotEq,), ast.NotEq: (ast.Eq,), ast.Lt: (ast.GtE, ast.LtE), ast.LtE: (ast.Gt, ast.Lt), ast.Gt: (ast.LtE, ast.GtE),
        ast.GtE: (ast.Lt, ast.Gt), ast.Is: (ast.IsNot,), ast.IsNot: (ast.Is,), ast.In: (ast.NotIn,), ast.NotIn: (ast.In,)}
REMOVABLE = (ast.Expr, ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete, ast.Raise, ast.Assert)


def mutants(path, line):
    """The source of `path` once per break of `line`: a statement removed, a comparison flipped, or a returned value made None."""
    tree, out = ast.parse(Path(path).read_text()), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and node.lineno == line:
            ops, comparators = node.ops, node.comparators
            for k, op in enumerate(ops):
                for flipped in FLIP.get(type(op), ()):
                    node.ops = [*ops[:k], flipped(), *ops[k + 1:]]
                    out.append(ast.unparse(tree))
            node.ops, node.comparators = [ast.Eq()], [node.left]  # always true
            out.append(ast.unparse(tree))
            node.ops, node.comparators = ops, comparators
        for block in (getattr(node, f, None) for f in ("body", "orelse", "finalbody")):
            for k, st in enumerate(block if isinstance(block, list) else []):
                if st.lineno != line:
                    continue
                if isinstance(st, ast.Return) and st.value and not (isinstance(st.value, ast.Constant) and st.value.value is None):
                    value, st.value = st.value, ast.Constant(None)
                    out.append(ast.unparse(tree))
                    st.value = value
                elif isinstance(st, REMOVABLE) and not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)):
                    block[k] = ast.Pass()
                    out.append(ast.unparse(tree))
                    block[k] = st
    return out


def run_mutant(scratch, root, test_file, cut, ids, timeout=BREAK_SECONDS):
    """The ids of the tests that fail while the break `cut` = (file, line, "mutant", n) is applied in the scratch copy."""
    path, line, _, n = cut
    return run_source(scratch, root, test_file, path, mutants(path, line)[n], ids, timeout)


def _run_break_worker(worker_id, scratch_base, root, path, files_to_copy, jobs, runner, results_lock, results_file, timeout):
    """Worker function to run breaks in parallel. Returns list of (cut, hit_ids) tuples."""
    worker_scratch = scratch_base / f"w{worker_id}"
    worker_scratch.mkdir(parents=True, exist_ok=True)

    for f in files_to_copy:
        src = Path(root, f)
        if src.is_file():
            (worker_scratch / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, worker_scratch / f)

    results_local = []
    for cut, ids in jobs:
        hit = sorted(runner(str(worker_scratch), root, path, cut, ids, timeout=timeout))
        results_local.append((cut, hit))
        with results_lock:
            with open(results_file, "a") as out:
                out.write(json.dumps([cut, hit]) + "\n")

    return results_local


def newest(path):
    """The latest modification time of a path, and of everything under it when it is a folder."""
    return max(os.path.getmtime(p) for p in [path, *Path(path).rglob("*")])


def clear_killed_runs():
    """Removes the scratch folders and result files of earlier runs that no run has changed for a day. A run killed before its own
    cleanup leaves them; a run still working changes its folder, so its folder is newer than a day."""
    for p in Path(tempfile.gettempdir()).iterdir():
        if SCRATCH.fullmatch(p.name):
            try:
                stale = time.time() - newest(p) > STALE_SECONDS
            except OSError:
                continue  # a run that finishes while this one reads its folder removes it: it is not stale
            if stale and p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif stale:
                p.unlink(missing_ok=True)


def screen(path):
    """(rows, report) for one test file: each spare test with the kept test that covers it, or None with a reason."""
    clear_killed_runs()
    load_avg, cores = os.getloadavg()[0], os.cpu_count() or 1
    if not advice(load_avg, cores)[1]:
        return None, "no result: load_guard.py does not allow mutations now"

    available_cores = max(1, cores - int(load_avg))

    with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
        module, root, tests = load(path)
        children = set()
        reached = {t.id(): covered(t, root, children) for t in tests}
        errored = [i for i, seen in reached.items() if seen is None]
        if len(errored) * 10 > len(tests):
            return None, f"no result: {len(errored)} of {len(tests)} tests error before any break"
        sizes = {t.id(): len(inspect.getsourcelines(getattr(t, t._testMethodName))[0]) for t in tests}
        harm = {t.id() for t in tests if HARM.search(t._testMethodName + (getattr(t, t._testMethodName).__doc__ or ""))}
        caught = {i: set() for i in reached}
        scratch = Path(tempfile.gettempdir(), "overlap-" + hashlib.sha1(subprocess.run(
            ["git", "-C", root, "diff", "HEAD"], capture_output=True, text=True).stdout.encode() + f"{path}{subprocess.run(['git', '-C', root, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout}".encode()).hexdigest()[:12])
        results = scratch.with_name(scratch.name + ".jsonl")  # beside the scratch folder, so a stopped run resumes after its folder is removed
        done = {}
        if results.is_file():
            for line in results.read_text().splitlines():
                cut, hit = json.loads(line)
                done[tuple(cut)] = hit

        try:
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

            candidate_every = {i: lines for i, lines in every.items() if i not in children and any(lines <= every[o] for o in every if o != i)}
            breaks_to_cover = set().union(*candidate_every.values()) if candidate_every else set()
            all_breaks = sorted(breaks(breaks_to_cover))

            def batch(runner, jobs):
                """Runs each (cut, ids) job not yet in `done`, in parallel, and saves each result."""
                todo = [j for j in jobs if j[0] not in done]
                with concurrent.futures.ThreadPoolExecutor(max_workers=available_cores) as executor:
                    lock = threading.Lock()
                    futures = [executor.submit(_run_break_worker, w, scratch, root, path, files_to_copy, todo[w * len(todo) // available_cores:(w + 1) * len(todo) // available_cores],
                                               runner, lock, str(results), break_timeout) for w in range(available_cores)]
                    for future in concurrent.futures.as_completed(futures):
                        done.update(future.result())

            reaching = lambda path, lo, hi: [i for i, seen in every.items() if any(f == path and lo <= n <= hi for f, n in seen)]
            batch(run_break, [(cut, reaching(cut[0], cut[1], cut[2])) for cut in all_breaks])
            for cut in all_breaks:
                for i in done[cut]:
                    caught[i].add(cut)

            spare = choose(sorted((i for i in candidate_every if caught[i] and i not in harm), key=lambda i: len(caught[i])), caught)
            fine = {i: set() for i in reached}
            if spare:
                lines = {pair for i in spare for pair in every[i]}
                jobs = [((f, n, "mutant", k), reaching(f, n, n)) for f, n in sorted(lines) for k in range(len(mutants(f, n)))]
                batch(run_mutant, jobs)
                for cut, ids in jobs:
                    for i in done[cut]:
                        fine[i].add(cut)
                spare = choose(sorted((i for i in spare if fine[i]), key=lambda i: len(fine[i])), fine)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)  # the copies go on a raise too; results.jsonl stays so a rerun resumes
        results.unlink(missing_ok=True)

    kept = {i for i in reached if i not in spare}
    cover = {}
    for i in spare:
        left, cover[i] = set(fine[i]), []
        while left:
            best = max((o for o in kept if fine[o] & left), key=lambda o: len(fine[o] & left))
            cover[i].append(best)
            left -= fine[best]
    name = lambda i: f"{path}::{i[len(module.__name__) + 1:]}"
    rows = [f"{name(i)}\tcovered by {', '.join(name(o) for o in cover[i])}" for i in spare]
    lines = sum(sizes.values())
    after = lines - sum(sizes[i] for i in spare)
    rows.append(f"tests {len(tests)} to {len(tests) - len(spare)}, test lines {lines} to {after}, {100 * (lines - after) // max(lines, 1)}% removed; "
                f"{len(errored)} erroring tests kept, {len(broken)} failing unbroken, {len(children)} not judged")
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
