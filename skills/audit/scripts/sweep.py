#!/usr/bin/env python3
"""The audit's mechanical sweep: candidates for deletion, splitting and merging, found with no model.

Usage:
    sweep.py [repo]            # prints one `kind  file:line  detail` row per candidate
    sweep.py --gate FILE...    # the commit gate: prints the rows the staged FILE... add, exits 1 when there are any
Kinds:
    unused-def   a top-level function or class in non-test code that nothing else names
    test-only    a top-level function or class that only tests name
    unpassed-param  a parameter with a default that no call in the repo passes, on a function something calls
    one-caller   a top-level function in non-test code with one call site, named in no test but its own
    orphan       a tracked script, doc or reference under scripts/, docs/, core/ or a skill's scripts/ and references/ that nothing else names by path or basename, bar the shipped files OliverCode reads and a folder and name a program quotes
    oversized    a tracked code file over the fileLines limit in docs/LIMITS.json (default 400)
    no-assert    a test with no assertion that can fail: no assert, self.assert*, self.fail or raises context outside an except handler
    duplicate-test  a test whose body (three statements or more) is identical to another test's body
    similar      a function five lines or more, 70% or more alike to one in another tracked .py file (the gate compares only the functions a commit adds or changes)
    misplaced-test  a test class in test_<name>.py that names nothing <name>.py defines, or a test file that imports another test file (not gated)
    unused-import  a name a .py file imports and never reads, bar __init__.py re-exports (not gated)
    edge         a comparison or timedelta cutoff in a non-test script that no test of its module names by value or constant (not gated)
    pinned-literal  a test string equal to a constant of a module the test imports (not gated)
    stale-name  an olivercode command in a doc or docstring that scripts/olivercode does not dispatch, or a backticked repo path no tracked file ends with (not gated)
    repeat-call, raw-subprocess, fixed-branch, direct-config-read, example-drift, absent-text, untested-refusal  see sweep_rows.py (not gated)
    debt         a `shortcut: <limit>, <when to upgrade>` comment in non-test code, or a long
                 function docs/LIMITS.json records with its reason; own section, never a candidate
Every row is a candidate for a reader to judge: a hook entry point or a CLI
handler is named by a string the sweep cannot see. It edits nothing and exits 0 on a finished run.
Tests: python3 -m unittest test_sweep   (from this scripts/ folder)
"""

import ast
import collections
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from _fleet import accepted, git, is_test, quoted, read, tracked as git_tracked
from cut_measure import alike, functions
import sweep_rows

CODE = {".py", ".sh", ".js", ".ts"}
TEXT = CODE | {".md", ".json", ".yml", ".yaml", ".toml", ".html", ""}
WORD = re.compile(r"\w+")
DEF = re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)", re.M)
# main is called by the runtime. Dunders are skipped by name.
RUNTIME = {"main"}
# Shipped files OliverCode reads from a set-up repo by these exact paths, so the repo never names them.
READS = {"docs/repo-structure-contract.md"}
LIMITS_FILE = "docs/LIMITS.json"
MIN_FUNC = 5  # the shortest function a similar row compares, in body lines
SHORTCUT = re.compile(r"(?:#|//)[ \t]*shortcut:[ \t]*([^\n]+)")
STALE_CMD = re.compile(r"(?:`|^[ \t]*(?:\$ )?)olivercode[ \t]+([a-z][\w-]*)", re.M)
STALE_PATH = re.compile(r"`([\w.-]+/[\w./-]*\.\w+)`")
DISPATCH = re.compile(r'cmd == "([\w-]+)"')


def tracked(repo):
    return [f for f in git_tracked(repo) if Path(f).suffix in TEXT]


def _read_file_lines(repo):
    """The fileLines limit from docs/LIMITS.json, or 400 when it is missing or unreadable."""
    text = read(repo, LIMITS_FILE)
    if not text:
        return 400
    try:
        data = json.loads(text)
    except ValueError:
        return 400
    return data.get("fileLines", 400) if isinstance(data, dict) else 400


def _can_fail(fn):
    """A test can fail when an assert statement, an assert*/fail* call or a raises call sits outside every except handler."""
    def walk(node, in_except):
        for ch in ast.iter_child_nodes(node):
            bad = in_except or isinstance(ch, ast.ExceptHandler)
            callee = ch.func if isinstance(ch, ast.Call) else None
            name = callee.attr if isinstance(callee, ast.Attribute) else callee.id if isinstance(callee, ast.Name) else ""
            if (not bad and (isinstance(ch, ast.Assert) or name.startswith(("assert", "fail")) or name == "raises")) or walk(ch, bad):
                return True
        return False
    return walk(fn, False)


def test_rows(text, files, trees):
    """no-assert and duplicate-test rows for the named test files; repeats are judged repo-wide."""
    seen, rows = {}, []
    for rel in sorted(f for f in text if f.endswith(".py") and is_test(f)):
        if rel not in trees:
            continue
        tree = trees[rel]
        for fn in ast.walk(tree):
            if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")):
                continue
            body = fn.body[1:] if ast.get_docstring(fn) else fn.body
            key = ast.dump(ast.Module(body=body, type_ignores=[])) if len(body) >= 3 else None
            where = f"{rel}:{fn.lineno}"
            owner = next((f"{c.name}::" for c in tree.body
                          if isinstance(c, ast.ClassDef) and fn in c.body), "")
            qname = f"{rel}::{owner}{fn.name}"
            if rel in files and not _can_fail(fn):
                rows.append(("no-assert", where, fn.name))
            if key in seen and rel in files:
                rows.append(("duplicate-test", where, f"{qname} repeats {seen[key]}"))
            if key:
                seen.setdefault(key, qname)
    return rows


def _tree(body):
    try:
        return ast.parse(body)
    except SyntaxError:
        return None


def _constants(tree):
    """The top-level UPPER_CASE names bound to one number or string, with their values."""
    out = {}
    for n in tree.body:
        if (isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) and n.targets[0].id.isupper()
                and isinstance(n.value, ast.Constant) and isinstance(n.value.value, (int, float, str)) and not isinstance(n.value.value, bool)):
            out[n.targets[0].id] = n.value.value
    return out


def _imported(tree):
    """The last dotted part of each module a tree imports, and each name it imports from one."""
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            names.add((n.module or "").split(".")[-1])
            names.update(a.name for a in n.names)
        elif isinstance(n, ast.Import):
            names.update(a.name.split(".")[-1] for a in n.names)
    return names


def _numbers(node, consts):
    """The numbers a cutoff operand holds: a literal, a module constant, or arithmetic on them. 0 and 1 are sign tests, not cutoffs."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        found = [node.value]
    elif isinstance(node, ast.Name) and isinstance(consts.get(node.id), (int, float)):
        found = [consts[node.id]]
    elif isinstance(node, ast.BinOp):
        found = _numbers(node.left, consts) + _numbers(node.right, consts)
    elif isinstance(node, ast.UnaryOp):
        found = _numbers(node.operand, consts)
    else:
        found = []
    return [v for v in found if v not in (0, 1)]


def _cutoffs(tree, consts):
    """(line, number) for each number under an ordering comparison or in a timedelta call."""
    for n in ast.walk(tree):
        if isinstance(n, ast.Compare) and any(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in n.ops):
            operands = [n.left, *n.comparators]
        elif isinstance(n, ast.Call) and "timedelta" in (getattr(n.func, "id", None), getattr(n.func, "attr", None)):
            operands = [k.value for k in n.keywords]
        else:
            continue
        for operand in operands:
            for v in _numbers(operand, consts):
                yield n.lineno, v


def guard_rows(text, files, trees):
    """edge and pinned-literal rows. An edge row is a cutoff in a non-test script that no test of its module names, by its value or by
    a constant's name. A module's tests are test_<name>.py or any test that imports it. A pinned-literal row is a test string equal to a
    constant of a module the test imports."""
    consts = {rel: _constants(t) for rel, t in trees.items()}
    imports = {rel: _imported(t) for rel, t in trees.items()}
    tests = [rel for rel in trees if is_test(rel)]
    modules = collections.defaultdict(list)
    for rel in (r for r in trees if not is_test(r)):
        modules[Path(rel).stem].append(rel)
    rows = []
    for rel in tests:
        pinned = collections.defaultdict(list)
        for mod in (m for stem in imports[rel] for m in modules.get(stem, [])):
            for name, value in consts[mod].items():
                if isinstance(value, str):
                    pinned[value].append(name)
        for n in ast.walk(trees[rel]):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in pinned:
                rows.append(("pinned-literal", f"{rel}:{n.lineno}", ", ".join(pinned[n.value])))
    for rel in trees:
        if is_test(rel) or "/scripts/" not in "/" + rel:
            continue
        stem = Path(rel).stem
        owners = [t for t in tests if Path(t).stem == f"test_{stem}" or stem in imports[t]]
        names = "\n".join(text[t] for t in owners)
        for line, value in _cutoffs(trees[rel], consts[rel]):
            named = [k for k, v in consts[rel].items() if v == value]
            guarded = re.search(r"(?<![\w.])%s(?![\w.])" % re.escape(str(value)), names) or any(re.search(r"\b%s\b" % k, names) for k in named)
            if not guarded:
                rows.append(("edge", f"{rel}:{line}", str(value)))
    return rows


def stale_rows(repo, files, text):
    """stale-name rows: an olivercode command in a markdown file or docstring that scripts/olivercode does not dispatch (none when the repo has no
    dispatcher), and a backticked repo path that no tracked file ends with and no Creates line names."""
    dispatch, paths, rows = set(DISPATCH.findall(text.get("scripts/olivercode", ""))), git_tracked(repo), []
    for rel in (f for f in files if f.endswith((".md", ".py")) and not is_test(f)):
        body = text[rel]
        creates = {p for line in body.splitlines() if "Creates:" in line for p in STALE_PATH.findall(line)}
        found = [(m.start(), f"olivercode {m.group(1)}") for m in STALE_CMD.finditer(body) if dispatch and m.group(1) not in dispatch]
        found += [(m.start(), m.group(1)) for m in STALE_PATH.finditer(body) if m.group(1) not in creates
                  and not any(p == m.group(1) or p.endswith("/" + m.group(1)) for p in paths)]
        rows += [("stale-name", f"{rel}:{body.count(chr(10), 0, at) + 1}", what) for at, what in found]
    return rows


def _sites(node, fn="<module>"):
    """Every call under node as (called name, enclosing function, Call)."""
    for ch in ast.iter_child_nodes(node):
        if isinstance(ch, ast.Call):
            f = ch.func
            yield (f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""), fn, ch
        yield from _sites(ch, ch.name if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn)


def _passes(call, i, param):
    """True when the call hands the parameter a value: by keyword, by position i, or through * or **."""
    return (any(k.arg in (None, param) for k in call.keywords)
            or any(isinstance(a, ast.Starred) for a in call.args) or (i is not None and len(call.args) > i))


def call_rows(files, text, words, trees):
    """unpassed-param and one-caller rows from the calls in every tracked .py file."""
    calls = collections.defaultdict(list)
    for rel, tree in trees.items():
        for name, fn, call in _sites(tree):
            calls[name].append((rel, fn, call))
    rows = []
    for rel, tree in trees.items():
        if is_test(rel):
            continue
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            if fn.name in RUNTIME or fn.name.startswith("__") or not calls[fn.name]:
                continue
            a = fn.args
            pos = a.posonlyargs + a.args
            skip = int(bool(pos) and pos[0].arg in ("self", "cls"))
            withdef = [(p.arg, i - skip) for i, p in enumerate(pos) if i >= len(pos) - len(a.defaults)]
            withdef += [(p.arg, None) for p, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None]
            for param, i in withdef:
                if not any(_passes(c, i, param) for _, _, c in calls[fn.name]):
                    rows.append(("unpassed-param", f"{rel}:{fn.lineno}", f"{fn.name} {param}"))
        for fn in (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            own = [s for s in calls[fn.name] if s[1] != fn.name and not is_test(s[0])]
            stem = Path(rel).stem
            others = [o for o in files if is_test(o) and Path(o).stem != f"test_{stem}" and fn.name in words[o]]
            if fn.name in RUNTIME or fn.name.startswith("__") or len(own) != 1 or others:
                continue
            rows.append(("one-caller", f"{rel}:{fn.lineno}", f"{fn.name} called by {own[0][0]}:{own[0][1]}"))
    return rows


def head_rows(repo):
    """{(kind, file, detail)} of the sweep run on a copy of the HEAD tree: the rows a commit finds already there. Empty when there is no commit."""
    done = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", "HEAD"], capture_output=True)
    if done.returncode:
        return set()
    with tempfile.TemporaryDirectory() as d:
        tarfile.open(fileobj=io.BytesIO(done.stdout)).extractall(d, filter="data")
        return {(kind, where.rsplit(":", 1)[0], detail) for kind, where, detail in sweep(d)}


def _source(text, name):
    """The source of the top-level function or class `name` in `text`, or None."""
    tree = _tree(text)
    return None if tree is None else next((ast.get_source_segment(text, n) for n in tree.body
                                           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name), None)


def moved_from(repo, rel, name):
    """The other files that held the top-level function or class `name` at HEAD with the source it has in `rel` now: it moved unchanged."""
    body = _source(read(repo, rel), name)
    if body is None:
        return []
    found = git(repo, "grep", "-lE", rf"^(async[[:space:]]+)?(def|class)[[:space:]]+{name}([^[:alnum:]_]|$)", "HEAD", "--", "*.py")
    olds = [line.split(":", 1)[1] for line in found.splitlines()]
    return [o for o in olds if o != rel and _source(git(repo, "show", f"HEAD:{o}"), name) == body]


def near_copies(repo, files, keep, changed=True):
    """similar rows: a function five body lines or more, 70% or more alike to a function of that size in another tracked .py file, code or
    test. With changed, only the functions the commit adds or changes in the files named; a function moved unchanged is in no other file."""
    funcs = {rel: [f for f in functions(read(repo, rel)) if len(f[1]) >= MIN_FUNC]
             for rel in tracked(repo) if rel.endswith(".py")}
    rows = []
    for rel in files:
        if rel not in funcs:
            continue
        head = {(key.split(":")[0], tuple(x)) for key, x in functions(git(repo, "show", f"HEAD:{rel}"))} if changed else set()
        for key, x in funcs[rel]:
            name, line = key.split(":")
            where = f"{rel}:{line}"
            if (name, tuple(x)) in head or ("similar", where) in keep or ("similar", rel) in keep:
                continue
            for other in funcs:
                if other == rel:
                    continue
                for okey, y in funcs[other]:
                    hit = alike(x, y)
                    if hit:
                        rows.append(("similar", where, f"{name} repeats {okey.split(':')[0]} in {other}, {hit[0]}% alike"))
    return rows


def layout_rows(text, files, trees):
    """misplaced-test: a test file importing a test_ file, or a TestCase class in test_<name>.py that reads no name <name>.py defines at
    top level. unused-import: a name a .py file imports and never reads (__init__.py re-exports, so it is skipped)."""
    tests = {Path(rel).stem for rel in trees if is_test(rel) and Path(rel).stem.startswith("test_")}
    defined = {Path(rel).stem: {n.name for n in t.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
               for rel, t in trees.items() if not is_test(rel)}
    rows = []
    for rel, tree in trees.items():
        stem, nodes = Path(rel).stem, list(ast.walk(tree))
        for n in nodes:
            mods = [n.module or ""] if isinstance(n, ast.ImportFrom) else [a.name for a in n.names] if isinstance(n, ast.Import) else []
            rows += [("misplaced-test", f"{rel}:{n.lineno}", f"imports test file {m.split('.')[-1]}") for m in mods if m.split(".")[-1] in tests - {stem}]
        if stem.startswith("test_") and stem[5:] in defined:
            for cls in (c for c in tree.body if isinstance(c, ast.ClassDef) and any(getattr(b, "attr", getattr(b, "id", "")) == "TestCase" for b in c.bases)):
                read = {x.id for x in ast.walk(cls) if isinstance(x, ast.Name)} | {x.attr for x in ast.walk(cls) if isinstance(x, ast.Attribute)}
                if not read & (defined[stem[5:]] | {stem[5:]}):
                    rows.append(("misplaced-test", f"{rel}:{cls.lineno}", f"{cls.name} calls nothing from {stem[5:]}.py"))
        read = {x.id for x in nodes if isinstance(x, ast.Name)}
        bound = [(n.lineno, a.asname or a.name.split(".")[0]) for n in nodes if isinstance(n, (ast.Import, ast.ImportFrom))
                 and getattr(n, "module", "") != "__future__" for a in n.names if a.name != "*"]
        rows += [("unused-import", f"{rel}:{line}", name) for line, name in bound if name not in read and not rel.endswith("__init__.py")]
    return rows


def gate_rows(repo, files):
    """The rows this commit adds on the files named: not already at HEAD, not accepted. A function moved unchanged from another file
    keeps the rows it had there. Plus the similar rows of near_copies."""
    keep, new, at_head = accepted(repo), [], None
    file_limit = _read_file_lines(repo)
    for kind, where, detail in sweep(repo, similar=False):
        rel = where.rsplit(":", 1)[0]
        if kind in ("debt", "edge", "pinned-literal", "stale-name", "misplaced-test", "unused-import", *sweep_rows.KINDS) or rel not in files or (kind, where) in keep or (kind, rel) in keep:
            continue
        head = git(repo, "show", f"HEAD:{rel}")  # "" when the file is new
        name = detail.split()[0]
        olds = moved_from(repo, rel, name) if kind in ("unused-def", "test-only", "unpassed-param", "one-caller") else []
        if kind in ("unused-def", "test-only") and (olds or re.search(rf"^[ \t]*(?:async\s+)?(?:def|class)\s+{re.escape(name)}\b", head, re.M)):
            continue
        if kind in ("unpassed-param", "one-caller", "duplicate-test", "no-assert"):
            at_head = head_rows(repo) if at_head is None else at_head
            if " called by " in detail:
                key = detail.split(" called by ")[0]
            else:
                key = detail.split(" repeats ")[0]
            if kind == "duplicate-test":
                if any(k == kind and r == rel and d.split(" repeats ")[0] == key
                       for k, r, d in at_head):
                    continue
            elif ((kind, rel, detail) in at_head or
                  any(k == kind and f in olds and d.split(" called by ")[0] == key
                      for k, f, d in at_head)):
                continue
        if kind == "orphan" and head:
            continue
        if kind == "oversized" and head.count("\n") > file_limit:
            continue
        new.append((kind, where, detail))
    return new + near_copies(repo, files, keep)


def _py_def_rows(rel, text, files, words):
    """unused-def and test-only rows for one .py file."""
    rows = []
    for m in DEF.finditer(text[rel]):
        name = m.group(1)
        if name in RUNTIME or name.startswith("__"):
            continue
        users = [o for o in files if o != rel and Path(o).suffix in CODE | {""}
                 and name in words[o]]
        own = words[rel][name] > 1
        line = text[rel].count("\n", 0, m.start()) + 1
        if not users and not own:
            rows.append(("unused-def", f"{rel}:{line}", name))
        elif users and all(is_test(o) for o in users) and not own:
            rows.append(("test-only", f"{rel}:{line}", name))
    return rows


def _orphan_rows(rel, text, files):
    """orphan rows: .py/.sh/.md files in scripts/docs/core that nothing names."""
    if not rel.endswith((".py", ".sh", ".md")) or is_test(rel):
        return []
    base = Path(rel).name
    parent = (rel.startswith(("scripts/", "docs/", "core/")) or
              "/scripts/" in rel or "/references/" in rel)
    if not parent or base in ("SKILL.md", "README.md", "CLAUDE.md", "__init__.py"):
        return []
    named = re.compile(r"(?<![\w.-])%s(?!\w)" % re.escape(base))
    stem = re.escape(Path(base).stem)
    imported = re.compile(
        r"^[ \t]*(?:(?:import|from)[ \t]+(?:[\w.]+\.)?%s\b|"
        r"from[ \t]+[\w.]+[ \t]+import[ \t]+[^\n]*\b%s\b)" %
        (stem, stem), re.M)
    refs = [o for o in files if o != rel and not is_test(o) and
            Path(base).stem in text[o] and
            (named.search(text[o]) or
             (Path(o).suffix in (".py", ".sh", "") and
              imported.search(text[o])))]
    folder = Path(rel).parent.name
    built = [o for o in files if o != rel and Path(o).suffix in CODE
             and not is_test(o) and
             all(re.search(r"""["']%s["']""" % re.escape(w), text[o])
                 for w in (folder, Path(base).stem))]
    if not refs and rel not in READS and not built:
        return [("orphan", rel, "nothing outside its own tests names it")]
    return []


def _size_debt_rows(rel, text, file_limit):
    """oversized and debt rows for one file."""
    rows = []
    n = text[rel].count("\n")
    if n > file_limit:
        rows.append(("oversized", f"{rel}:1", f"{n} lines"))
    for m in SHORTCUT.finditer(text[rel]):
        line = text[rel].count("\n", 0, m.start()) + 1
        rows.append(("debt", f"{rel}:{line}", m.group(1).strip()))
    return rows


def _file_rows(rel, text, files, words, file_limit):
    """unused-def, test-only, orphan, oversized and debt rows for one file."""
    rows = []
    if Path(rel).suffix == ".py" and not is_test(rel):
        rows.extend(_py_def_rows(rel, text, files, words))
    rows.extend(_orphan_rows(rel, text, files))
    if Path(rel).suffix in CODE and not is_test(rel):
        rows.extend(_size_debt_rows(rel, text, file_limit))
    if rel == "docs/LIMITS.json":
        rows.extend(("debt", rel, f"long function {name}, about {row['lines']} lines, "
                     f"because {row['because']}")
                    for name, row in json.loads(text[rel]).get("longFunctions", {}).items())
    return rows


def sweep(repo, similar=True):
    files = tracked(repo)
    text = {rel: read(repo, rel) for rel in files}
    words = {rel: collections.Counter(WORD.findall(body)) for rel, body in text.items()}
    trees = {rel: t for rel in files if rel.endswith(".py") and (t := _tree(text[rel])) is not None}
    file_limit = _read_file_lines(repo)
    rows = [r for rel in files for r in _file_rows(rel, text, files, words, file_limit)]
    return (rows + call_rows(files, text, words, trees) + test_rows(text, set(files), trees) +
            guard_rows(text, files, trees) + stale_rows(repo, files, text) +
            (near_copies(repo, files, set(), changed=False) if similar else []) +
            layout_rows(text, files, trees) + sweep_rows.rows(files, text, trees))


def show(kind, where, detail):
    print(f"{kind:11} {quoted(where)}  {detail}")


def main(argv):
    if len(argv) > 1 and argv[1] == "--gate":
        start = time.time()
        rows = gate_rows(".", argv[2:])
        for kind, where, detail in rows:
            show(kind, where, detail)
        if rows:
            print("Fix: delete it, merge it into the test it repeats, give the test an assertion, or add 'Accepted: KIND WHERE - reason' to docs/AUDIT-ACCEPTED.md")
        print(f"audit sweep: {len(rows)} rows in {time.time() - start:.1f}s")
        return 1 if rows else 0
    repo = argv[1] if len(argv) > 1 else "."
    rows = sweep(repo)
    for kind, where, detail in rows:
        if kind != "debt":
            show(kind, where, detail)
    debt = [r for r in rows if r[0] == "debt"]
    if debt:
        print("debt:")
        for kind, where, detail in debt:
            show(kind, where, detail)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
