#!/usr/bin/env python3
"""Measures where a repo can shrink. It reads git and test files and edits nothing.

Usage:
    cut_measure.py [repo]
    cut_measure.py --map [repo]           # adds `module` rows: file, test lines, code lines, ratio (runs every test)
    cut_measure.py --similar [repo]       # adds `similar` rows: function pairs in one Python file that are 70% or more alike
    cut_measure.py --style [repo]         # adds `style` rows: the repo against the lean code baseline in docs/LIMITS.json
    cut_measure.py --trace OUT [repo] -- ARGS...   # runs `olivercode ARGS` and its child Python processes under sys.monitoring, writes OUT (any path the caller gives, e.g. in the audit report folder)
Prints tab-separated rows:
    test     file, lines, tests, repeated, text_only, doc_reading, longest
    commit   hash, net new tests (for each commit that changes a test file)
    burst    file, most commits in any 14 days (non-test files with ten or more)
repeated: lines of 25+ characters used again after their first use. text_only: tests whose only calls are self.assert* checks
and compare a string literal. doc_reading: tests that name a .md file. longest: lines of the longest test.
module: test lines that cover a module (from overlap.py --map, summed over test files) against its code lines.
style    measure, figure, limit, files that break it -- comment share, story numbers in code, line
         width, function length, file length and test share (against docs/LIMITS.json), each over
         every tracked Python file, then markdown bytes (over every tracked .md file), then the
         docs/STYLE.md density figures over the tracked Python and Rust files outside tests:
         function count, lines per function, one-statement functions, wrappers that only return one
         call, defined names called once and function docstring lines.
OUT lists every function in scripts/lib and scripts/hooks as `ran`, `not run` or `kept` (install, uninstall, watch, guide, telemetry), one `status<TAB>file:line<TAB>name` row each.
Tests: python3 -m unittest test_cut_measure   (from this scripts/ folder)
"""

import ast
import collections, difflib, itertools
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from _fleet import git, is_test, read, tracked
from overlap import coverage_map

WINDOW, BURST, MIN_LINE, SIMILAR = 14 * 86400, 10, 25, 0.7
KEPT = ("install", "uninstall", "watch", "guide", "telemetry")
CODE_DIRS = ("scripts/lib", "scripts/hooks")
LIMITS_FILE = "docs/LIMITS.json"
STORY_NUMBER = re.compile(r"#\d{2,6}")


HOOK = """import atexit, os, sys
mon, ran, dirs = sys.monitoring, set(), tuple(os.environ["CUT_TRACE_DIRS"].split(os.pathsep))
def start(code, offset):
    if code.co_filename.startswith(dirs):
        ran.add((code.co_filename, code.co_firstlineno))
    return mon.DISABLE
def save():
    with open(os.path.join(os.environ["CUT_TRACE_OUT"], str(os.getpid())), "w") as f:
        f.write("".join(f"{n}\\t{l}\\n" for n, l in ran))
mon.use_tool_id(mon.PROFILER_ID, "cut_measure")
mon.register_callback(mon.PROFILER_ID, mon.events.PY_START, start)
mon.set_events(mon.PROFILER_ID, mon.events.PY_START)
atexit.register(save)
"""


def trace_run(repo, args):
    """The (file, line) of every function under CODE_DIRS that starts while `olivercode ARGS` runs, child Python processes included.

    shortcut: a child that runs `python -I`/`-S` or ends with os._exit is not seen, upgrade when a real drain shows a gap."""
    dirs = os.pathsep.join(str((repo / d).resolve()) + "/" for d in CODE_DIRS)
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "sitecustomize.py").write_text(HOOK, encoding="utf-8")
        env = {**os.environ, "CUT_TRACE_DIRS": dirs, "CUT_TRACE_OUT": tmp, "PYTHONPATH": os.pathsep.join(filter(None, [tmp, os.environ.get("PYTHONPATH")]))}
        subprocess.run([sys.executable, str(repo / "scripts/olivercode"), *args], env=env, check=False)
        return {(n, int(l)) for f in Path(tmp).glob("[0-9]*") for n, l in (x.split("\t") for x in f.read_text().splitlines())}


def trace_rows(repo, ran):
    """(status, file:line, name) for every function under CODE_DIRS: kept when its file or name holds a KEPT word, else ran or not run."""
    rows = []
    for d in CODE_DIRS:
        for path in sorted((repo / d).glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    first = min([node.lineno] + [x.lineno for x in node.decorator_list])
                    kept = any(w in path.stem or w in node.name for w in KEPT)
                    status = "kept" if kept else "ran" if (str(path.resolve()), first) in ran else "not run"
                    rows.append((status, f"{path.relative_to(repo)}:{node.lineno}", node.name))
    return rows


def measure(source):
    """(lines, tests, repeated, text_only, doc_reading, longest) of one Python test file's text."""
    lines = source.splitlines()
    counts = collections.Counter(s for s in (l.strip() for l in lines) if len(s) >= MIN_LINE)
    repeated = sum(n - 1 for n in counts.values())
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return len(lines), 0, repeated, 0, 0, 0
    tests = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]
    text_only = doc = longest = 0
    for fn in tests:
        longest = max(longest, fn.end_lineno - fn.lineno + 1)
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        strings = [n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        doc += any(".md" in s for s in strings)
        # text-only: every call in the test is a self.assert* check, so a call to a helper or module counts as running code
        text_only += bool(strings) and all(isinstance(c.func, ast.Attribute) and c.func.attr.startswith("assert") for c in calls)
    return len(lines), len(tests), repeated, text_only, doc, longest


def functions(source):
    """(name:line, normalised body lines) for each function in a Python file's source; [] when it does not parse."""
    try: tree = ast.parse(source)
    except SyntaxError: return []
    return [(f"{n.name}:{n.lineno}", [re.sub(r"\d+", "N", re.sub(r"\"[^\"]*\"|'[^']*'", "S", l.strip())) for l in source.splitlines()[n.lineno:n.end_lineno] if l.strip()]) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def comment_lines(source):
    """Comment and docstring line count in one Python file's text: lines starting with # plus the lines of every
    module, class and function docstring; 0 when it does not parse."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0
    doc = sum(n.body[0].end_lineno - n.body[0].lineno + 1 for n in ast.walk(tree)
              if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and ast.get_docstring(n))
    return doc + sum(1 for l in source.splitlines() if l.strip().startswith("#"))


def style_limits(repo):
    """The lean code baseline in docs/LIMITS.json, or {} when it is missing, unreadable or not an object."""
    text = read(repo, LIMITS_FILE)
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def baseline_rows(limits, py, source, lines, total_lines):
    """(measure, figure, limit, files that break it) against docs/LIMITS.json: comment share, story numbers in code,
    line width and function length, each over every tracked Python file."""
    comment = {f: comment_lines(s) for f, s in source.items()}
    comment_limit = limits.get("commentShare", 1)
    over_comment = sorted(f for f in py if lines[f] and comment[f] / len(lines[f]) > comment_limit)
    comment_row = ("comment share", f"{round(100 * sum(comment.values()) / total_lines, 1)}%", f"{comment_limit:.0%}", over_comment)

    numbers = {f: len(STORY_NUMBER.findall(s)) for f, s in source.items()}
    number_limit = limits.get("storyNumbers", 0)
    number_row = ("story numbers in code", sum(numbers.values()), number_limit, sorted(f for f, n in numbers.items() if n > number_limit))

    width = limits.get("lineWidth", 100)
    wide = {f: sum(1 for l in lines[f] if len(l) > width) for f in py}
    width_row = ("line width", sum(wide.values()), width, sorted(f for f, n in wide.items() if n))

    cap = 2 * limits.get("functionLines", 40)  # the style gate blocks only past twice functionLines
    bad = {f: sum(1 for fn in py_density(source[f])[0] if fn[1] > cap) for f in py}
    func_row = ("function length", sum(bad.values()), cap, sorted(f for f, n in bad.items() if n))
    return [comment_row, number_row, width_row, func_row]


def size_rows(repo, limits, py, lines):
    """(measure, figure, limit, files that break it) against docs/LIMITS.json: file length and test
    share (test lines against the same-named source file's) over every tracked Python file, then
    markdown bytes over every tracked .md file."""
    file_limit = limits.get("fileLines", 400)
    over_files = sorted(f for f in py if len(lines[f]) > file_limit)
    file_row = ("file length", f"{len(over_files)}/{len(py)}", file_limit, over_files)

    share_limit = limits.get("testShare", 1)
    by_base = {}  # basename -> the first tracked file of it, so test_X.py pairs with X.py whatever folder each lives in
    for f in py:
        by_base.setdefault(f.rsplit("/", 1)[-1], f)
    pairs = [(f, by_base[f.rsplit('/', 1)[-1][5:]]) for f in py
             if f.rsplit("/", 1)[-1].startswith("test_") and f.rsplit("/", 1)[-1][5:] in by_base]
    test_total, code_total = sum(len(lines[t]) for t, c in pairs) or 0, sum(len(lines[c]) for t, c in pairs) or 1
    over_tests = sorted(t for t, c in pairs if lines[c] and len(lines[t]) / len(lines[c]) > share_limit)
    test_row = ("test share", f"{round(100 * test_total / code_total, 1)}%", f"{share_limit:.0%}", over_tests)

    md = {f: len(read(repo, f).encode("utf-8")) for f in tracked(repo) if f.endswith(".md")}
    doc_limit = limits.get("docBytes", 10240)
    over_docs = sorted(f for f, n in md.items() if n > doc_limit)
    doc_row = ("markdown bytes", f"{sum(md.values()) // 1024}KB", f"{doc_limit // 1024}KB", over_docs)
    return [file_row, test_row, doc_row]


def py_density(source):
    """(functions, called names) of a Python file; a function is (name, lines, one statement,
    only returns a call, docstring lines)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [], []
    funcs, calls = [], []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            calls.append(getattr(n.func, "id", getattr(n.func, "attr", None)))
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        documented = ast.get_docstring(n) is not None
        body = n.body[documented:]
        one = len(body) == 1
        wrapper = one and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call)
        doc = n.body[0].end_lineno - n.body[0].lineno + 1 if documented else 0
        funcs.append((n.name, n.end_lineno - n.lineno + 1, one, wrapper, doc))
    return funcs, calls


RUST_FN = re.compile(r"^((?:[ \t]*(?:///.*\n|#\[[^\]]*\][ \t]*\n?))*)"  # doc lines and attributes
                     r"[ \t]*(?:pub(?:\([^)]*\))?\s+)?"
                     r"(?:(?:const|async|unsafe|extern(?:\s+\"[^\"]*\")?)\s+)*"
                     r"\bfn\s+(\w+)(?:\[[^\]]*\]|[^{;\[])*\{", re.M)
RUST_CALL = re.compile(r"(?<!fn )\b([A-Za-z_]\w*)\s*\(")


def rust_density(source):
    """py_density for a Rust file, each body found by counting braces.

    shortcut: a brace inside a string or char literal is counted, upgrade if a real file
    trips it."""
    funcs = []
    for m in RUST_FN.finditer(source):
        end, depth = m.end(), 1
        while depth and end < len(source):
            depth += {"{": 1, "}": -1}.get(source[end], 0)
            end += 1
        body = [l.strip() for l in source[m.end():end - 1].splitlines()
                if l.strip() and not l.strip().startswith("//")]
        one = len(body) == 1
        wrapper = one and bool(re.fullmatch(r"(return\s+)?[\w:.]+\([^()]*\)\??;?", body[0]))
        lines = source[m.end(1):end].count("\n") + 1
        doc = sum(l.lstrip().startswith("///") for l in m[1].splitlines())
        funcs.append((m[2], lines, one, wrapper, doc))
    return funcs, RUST_CALL.findall(source)


def density_rows(repo):
    """The docs/STYLE.md figures over the tracked Python and Rust files outside tests. They have no
    limit and no breaking files, since docs/LIMITS.json sets none."""
    funcs, calls = [], collections.Counter()
    for f in tracked(repo):
        if f.endswith((".py", ".rs")) and not is_test(f):
            found, called = (py_density if f.endswith(".py") else rust_density)(read(repo, f))
            funcs += found
            calls.update(called)
    names, lengths, one, wrappers, docs = zip(*funcs) if funcs else ((),) * 5
    once = sum(calls[n] == 1 for n in set(names))
    figures = {"function count": len(funcs),
               "lines per function": round(sum(lengths) / max(len(funcs), 1), 1),
               "one-statement functions": sum(one),
               "wrappers that only return one call": sum(wrappers),
               "names called once": f"{once}/{len(set(names))}",
               "docstring lines": sum(docs)}
    return [(name, figure, "", []) for name, figure in figures.items()]


def style_rows(repo):
    """(measure, figure, limit, files that break it): the docs/LIMITS.json baseline rows, then the
    docs/STYLE.md density rows."""
    limits = style_limits(repo)
    py = sorted(f for f in tracked(repo) if f.endswith(".py"))
    source = {f: read(repo, f) for f in py}
    lines = {f: s.splitlines() for f, s in source.items()}
    total_lines = sum(len(l) for l in lines.values()) or 1
    rows = baseline_rows(limits, py, source, lines, total_lines)
    return rows + size_rows(repo, limits, py, lines) + density_rows(repo)


def alike(x, y):
    """(percent alike, lines that differ, lines a merge saves) of two normalised bodies when they are 70% or more alike, else None."""
    if not x or not y or 2 * min(len(x), len(y)) < SIMILAR * (len(x) + len(y)): return None  # a length gap alone rules a pair out
    shared = sum(k.size for k in difflib.SequenceMatcher(None, x, y, autojunk=False).get_matching_blocks())
    if 2 * shared >= SIMILAR * (len(x) + len(y)): return round(200 * shared / (len(x) + len(y))), len(x) + len(y) - 2 * shared, shared


def similar_rows(rel, source):
    """(file, a:line, b:line, percent alike, lines that differ, lines a merge saves) for each pair of functions in a file."""
    funcs = functions(source)
    for (a, x), (b, y) in itertools.combinations(funcs, 2):
        hit = alike(x, y)
        if hit: yield (rel, a, b, *hit)


def commit_rows(repo):
    """(hash, net new test defs) for each commit that touches a test file, oldest first."""
    out = git(repo, "log", "--reverse", "-U0", "--format=%x00%h", "-p")
    net, file, rows = collections.OrderedDict(), "", None
    for line in out.splitlines():
        if line.startswith("\0"):
            rows = net.setdefault(line[1:], [False, 0])
        elif line.startswith("diff --git "):  # the b/ path, which a deleted file's +++ line (/dev/null) does not give
            file = line.rsplit(" b/", 1)[-1]
        elif rows is not None and is_test(file) and re.match(r"[+-]\s*(async\s+)?def test", line):
            rows[0] = True
            rows[1] += 1 if line[0] == "+" else -1
    return [(h, n) for h, (hit, n) in net.items() if hit]


def burst_rows(repo):
    """(file, most commits in any 14 days) for each non-test file with ten or more."""
    times = collections.defaultdict(list)
    stamp = 0
    for line in git(repo, "log", "--name-only", "--format=@%ct").splitlines():
        if line.startswith("@"):
            stamp = int(line[1:])
        elif line and not is_test(line):
            times[line].append(stamp)
    rows = []
    for file, ts in times.items():
        ts.sort()
        best = max(sum(1 for t in ts if start <= t < start + WINDOW) for start in ts)
        if best >= BURST:
            rows.append((file, best))
    return sorted(rows, key=lambda r: -r[1])


def module_rows(repo, files):
    """(file, test lines, code lines) per module the given test files cover, test lines summed over the files."""
    total = collections.defaultdict(lambda: [0, 0])
    for rel in files:
        for f, (test_lines, code_lines) in coverage_map(repo / rel)[1].items():
            total[f][0] += test_lines
            total[f][1] = code_lines
    return sorted(((Path(f).relative_to(repo.resolve()), *n) for f, n in total.items()), key=lambda r: -r[1] / r[2])


def main(argv):
    argv = list(argv)
    out = argv.pop(argv.index("--trace") + 1) if "--trace" in argv else None
    args = argv[argv.index("--") + 1:] if "--" in argv else []
    argv = argv[:argv.index("--")] if "--" in argv else argv
    flags = [a for a in argv if a in ("--map", "--trace", "--similar", "--style")]
    argv = [a for a in argv if a not in flags]
    repo = Path(argv[1] if len(argv) > 1 else ".")
    if out:
        rows = trace_rows(repo, trace_run(repo.resolve(), args))
        Path(out).write_text("".join("\t".join(r) + "\n" for r in rows), encoding="utf-8")
        print(f"trace: {sum(r[0] == 'ran' for r in rows)} ran, {sum(r[0] == 'not run' for r in rows)} not run, {sum(r[0] == 'kept' for r in rows)} kept -> {out}")
        return 0
    tests = sorted(f for f in tracked(repo) if is_test(f) and f.endswith(".py"))
    for rel in tests:
        print("test", rel, *measure(read(repo, rel)), sep="\t")
    if "--map" in flags:
        for f, test_lines, code_lines in module_rows(repo, tests):
            print("module", f, test_lines, code_lines, f"{test_lines / code_lines:.2f}", sep="\t")
    if "--similar" in flags:
        for row in (r for f in tracked(repo) if f.endswith(".py") for r in similar_rows(f, read(repo, f))): print("similar", *row, sep="\t")
    if "--style" in flags:
        for name, figure, limit, files in style_rows(repo):
            print("style", name, figure, limit, *files, sep="\t")
    for row in commit_rows(repo):
        print("commit", *row, sep="\t")
    for row in burst_rows(repo):
        print("burst", *row, sep="\t")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
