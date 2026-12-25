#!/usr/bin/env python3
"""The audit's mechanical sweep: candidates for deletion, splitting and merging, found with no model.

Usage:
    sweep.py [repo]            # prints one `kind  file:line  detail` row per candidate
Kinds:
    unused-def   a top-level function or class (Python, or JavaScript in .js, .mjs and .cjs) in non-test code that nothing else names
    test-only    a top-level function or class that only tests name
    unpassed-param  a parameter with a default that no call in the repo passes, on a function something calls
    orphan       a tracked script, doc or reference under scripts/, docs/, core/ or a skill's scripts/ and references/ that nothing else names by path or basename, bar the shipped files OliverCode reads and a folder and name a program quotes
    no-assert    a test with no assertion that can fail: no assert, self.assert*, self.fail or raises context outside an except handler
    duplicate-test  a test whose body (three statements or more) is identical to another test's body
    similar      a function five lines or more, 70% or more alike to one in another tracked .py file
    misplaced-test  a test class in test_<name>.py that names nothing <name>.py defines, or a test file that imports another test file
    unused-import  a name a .py file imports and never reads, bar __init__.py re-exports
    unused-value  a local name a function sets by plain assignment and neither it nor a nested function reads
    unused-method  a method in non-test code that no file names, bar dunders and classes with a base the repo does not define
    unreachable  a statement after a return, raise, break or continue in the same block
    edge         a comparison or timedelta cutoff in a non-test script that no test of its module names by value or constant
    pinned-literal  a test string equal to a constant of a module the test imports
    stale-name  an olivercode command in a doc or docstring that scripts/olivercode does not dispatch, or a backticked repo path no tracked file ends with
    repeat-call  a function that makes one identical git, gh, helper or open call twice
    raw-subprocess  a git or gh subprocess call outside the repo's helper (a scripts/lib function that runs ["git", *args]), or with no timeout
    fixed-branch  a literal main, master, origin/main or origin/master in a git call's arguments
    direct-config-read  a .py file that reads a config, settings or .local. file by name when a loader (a config module or a load* function) reads it too
    example-drift  a key of a tracked *example*.json whose value differs from a DEFAULTS dict in the code
    absent-text  an assertNotIn literal that no tracked file outside tests holds
    untested-refusal  a Refused, SystemExit or sys.exit message literal that no test contains
    import-loop  two or more non-test .py modules that import each other, directly or through others
    upward-import  a module in a lib, core or shared folder that imports a module outside those folders
    tool-spread  an outside program (git, gh, any list-form subprocess call) run from MANY_FILES non-test files or more
    long-function  a non-test function over MAX_FUNC lines
    fail-open    a line in a hook, gate or guard file that allows on an error: a return of True, 0 or an allow string inside an except handler, or `|| true`
    dependency   a requirements entry with no pinned version, or a curl or wget piped into a shell
    debt         a `shortcut: <limit>, <when to upgrade>` comment in non-test code
The debt, edge and untested-refusal rows print last, each kind under its own heading, and are never candidates. Every other row is a candidate for a reader to judge: a hook entry point or a CLI
handler is named by a string the sweep cannot see. It edits nothing and exits 0 on a finished run.
In a repo with no .py file it prints `architecture: skipped, N .ext files not parsed` as a gap line before the rows, for each code language in change_check.CODE that the sweep does not read.
Tests: python3 -m unittest test_sweep   (from this scripts/ folder)
"""

import ast
import collections
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))  # OliverCode's lib, for the gap line
from lib import cmd_gap  # noqa: E402
from _fleet import LISTED, is_test, quoted, read, tracked as git_tracked
from change_check import CODE as LANGUAGES
from cut_measure import alike, functions

CODE = {".py", ".sh", ".js", ".mjs", ".cjs", ".ts"}  # the languages the sweep reads; any other LANGUAGES file is named as not parsed
TEXT = CODE | {".md", ".json", ".yml", ".yaml", ".toml", ".html", ".txt", ""}
WORD = re.compile(r"\w+")
DEF = re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)", re.M)
JS_DEF = re.compile(r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\s*\*?|class)\s+([A-Za-z_]\w*)", re.M)
DEFS = {".py": DEF, ".js": JS_DEF, ".mjs": JS_DEF, ".cjs": JS_DEF}  # the top-level definitions unused-def and test-only read, by suffix
# main is called by the runtime. Dunders are skipped by name.
RUNTIME = {"main"}
# Shipped files OliverCode reads from a set-up repo by these exact paths, so the repo never names them.
READS = {"docs/repo-structure-contract.md"}
MAX_FUNC = 100  # the longest function that raises no long-function row, in lines
MANY_FILES = 4  # the fewest files running one outside program that raise a tool-spread row
LOW = {"lib", "core", "shared"}  # folders that hold the layer other code builds on
MIN_PARAGRAPH = 20  # the shortest markdown paragraph a similar row compares, in words
MIN_FUNC = 5  # the shortest function a similar row compares, in body lines
SHORTCUT = re.compile(r"(?:#|//)[ \t]*shortcut:[ \t]*([^\n]+)")
STALE_CMD = re.compile(r"(?:`|^[ \t]*(?:\$ )?)olivercode[ \t]+([a-z][\w-]*)", re.M)
STALE_PATH = re.compile(r"`([\w.-]+/[\w./-]*\.\w+)`")
DISPATCH = re.compile(r'cmd == "([\w-]+)"')
BRANCHES = {"main", "master", "origin/main", "origin/master"}
SPAWN = {"run", "check_output", "check_call", "call", "Popen"}
READERS = {"open", "read_text", "read_bytes", "load", "loads", "safe_load"}
CONFIG = (".json", ".toml", ".yml", ".yaml")
EXITS = {"Refused", "SystemExit", "exit"}


def tracked(repo):
    return [f for f in git_tracked(repo) if Path(f).suffix in TEXT]


def _name(call):
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _calls(node):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)]


def _defs(tree):
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _line(body, at):
    return body.count("\n", 0, at) + 1


def _can_fail(fn):
    """A test can fail when an assert statement, an assert*/fail* call or a raises call sits outside every except handler."""
    def walk(node, in_except):
        for ch in ast.iter_child_nodes(node):
            bad = in_except or isinstance(ch, ast.ExceptHandler)
            name = _name(ch) if isinstance(ch, ast.Call) else ""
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
        for fn in _defs(tree):
            if not fn.name.startswith("test"):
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


GUARD_FILE = re.compile(r"hook|gate|guard", re.I)


def _allows(node):
    return isinstance(node, ast.Constant) and (node.value is True or type(node.value) is int and node.value == 0 or isinstance(node.value, str) and "allow" in node.value.lower())


def fail_open_rows(text, files, trees):
    """a guard file that allows on an error: a handler returning an allow value, or a shell line ending `|| true`."""
    rows = []
    for rel in (r for r in files if GUARD_FILE.search(r) and not is_test(r)):
        if rel in trees:
            rows.extend(("fail-open", f"{rel}:{r.lineno}", "except handler returns allow") for h in ast.walk(trees[rel])
                        if isinstance(h, ast.ExceptHandler) for r in ast.walk(h) if isinstance(r, ast.Return) and _allows(r.value))
        elif rel.endswith(".sh") or "#!" in text[rel][:2]:
            rows.extend(("fail-open", f"{rel}:{n}", line.strip()) for n, line in enumerate(text[rel].splitlines(), 1)
                        if re.search(r"\|\|[ \t]*true[ \t]*$", line) and not line.lstrip().startswith("#"))
    return rows


PIPED = re.compile(r"\b(?:curl|wget)\b[^\n|]*\|[ \t]*(?:sudo[ \t]+)?(?:ba|z)?sh\b")


def dependency_rows(text, files):
    """a requirements entry with no pinned version, and a download piped into a shell."""
    rows = []
    for rel in (r for r in files if not is_test(r)):
        if re.fullmatch(r"requirements[\w.-]*\.txt", Path(rel).name):
            rows.extend(("dependency", f"{rel}:{n}", f"{line.strip()} has no pinned version") for n, line in enumerate(text[rel].splitlines(), 1)
                        if line.strip() and not line.lstrip().startswith(("#", "-")) and not re.search(r"==|===|@", line))
        if Path(rel).suffix in {".sh", ".md", ""}:
            rows.extend(("dependency", f"{rel}:{_line(text[rel], m.start())}", "pipes a download into a shell") for m in PIPED.finditer(text[rel]))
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
        rows += [("stale-name", f"{rel}:{_line(body, at)}", what) for at, what in found]
    return rows


def _passes(call, i, param):
    """True when the call hands the parameter a value: by keyword, by position i, or through * or **."""
    return (any(k.arg in (None, param) for k in call.keywords)
            or any(isinstance(a, ast.Starred) for a in call.args) or (i is not None and len(call.args) > i))


def call_rows(trees):
    """unpassed-param rows from the calls in every tracked .py file."""
    calls = collections.defaultdict(list)
    for tree in trees.values():
        for call in _calls(tree):
            calls[_name(call)].append(call)
    rows = []
    for rel, tree in trees.items():
        if is_test(rel):
            continue
        for fn in _defs(tree):
            if fn.name in RUNTIME or fn.name.startswith("__") or not calls[fn.name]:
                continue
            a = fn.args
            pos = a.posonlyargs + a.args
            skip = int(bool(pos) and pos[0].arg in ("self", "cls"))
            withdef = [(p.arg, i - skip) for i, p in enumerate(pos) if i >= len(pos) - len(a.defaults)]
            withdef += [(p.arg, None) for p, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None]
            for param, i in withdef:
                if not any(_passes(c, i, param) for c in calls[fn.name]):
                    rows.append(("unpassed-param", f"{rel}:{fn.lineno}", f"{fn.name} {param}"))
    return rows


def paragraphs(source):
    """(first line, words) of each markdown paragraph of MIN_PARAGRAPH words or more."""
    found, start, block = [], 0, []
    for n, line in enumerate(source.splitlines() + [""], 1):
        if line.strip():
            start = start if block else n
            block = block + line.split()
        else:
            if len(block) >= MIN_PARAGRAPH:
                found.append((start, block))
            block = []
    return found


def near_copies(text, files):
    """similar rows: a function five body lines or more, or a markdown paragraph of 20 words or more, 70% or more alike to one of that size in
    another tracked file of the same kind, code or test."""
    funcs = {rel: [(k, x) for k, x in functions(text[rel]) if len(x) >= MIN_FUNC] for rel in files if rel.endswith(".py")}
    docs = {rel: [(f"paragraph:{n}", w) for n, w in paragraphs(text[rel])] for rel in files if rel.endswith(".md")}
    rows = []
    for group in (funcs, docs):
        for rel, mine in group.items():
            for key, x in mine:
                name, line = key.split(":")
                for other, theirs in group.items():
                    if other == rel:
                        continue
                    for okey, y in theirs:
                        hit = alike(x, y)
                        if hit:
                            rows.append(("similar", f"{rel}:{line}", f"{name} repeats {okey.split(':')[0]} in {other}, {hit[0]}% alike"))
    return rows


def _argv(call):
    """The first element of a subprocess call's list argument when it is git or gh, else None."""
    if _name(call) in SPAWN and call.args and isinstance(call.args[0], ast.List) and call.args[0].elts:
        head = call.args[0].elts[0]
        if isinstance(head, ast.Constant) and head.value in ("git", "gh"):
            return call.args[0]
    return None


def _own_calls(fn):
    """The calls in a function's body, not in the functions or lambdas nested in it."""
    stack, out = list(fn.body), []
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(n, ast.Call):
            out.append(n)
        stack.extend(ast.iter_child_nodes(n))
    return out


def _helpers(trees):
    """(module stem, function) for each scripts/lib function that runs ["git", *args], and the functions of its module that call it."""
    found = set()
    for rel, tree in trees.items():
        if not rel.startswith("scripts/lib/") or is_test(rel):
            continue
        wrap = {fn.name for fn in _defs(tree) if any((a := _argv(c)) is not None and any(isinstance(e, ast.Starred) for e in a.elts)
                                                     for c in _own_calls(fn))}
        stem = Path(rel).stem
        local = lambda f: isinstance(f, ast.Name) or isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == stem
        wrap |= {fn.name for fn in tree.body if isinstance(fn, ast.FunctionDef) and any(local(c.func) and _name(c) in wrap for c in _own_calls(fn))}
        found |= {(stem, w) for w in wrap}
    return found


def _calls_helper(call, helpers, imported):
    f = call.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        return (f.value.id, f.attr) in helpers
    return isinstance(f, ast.Name) and f.id in imported


def call_shape_rows(trees):
    """repeat-call, raw-subprocess and fixed-branch rows."""
    helpers, rows = _helpers(trees), []
    for rel, tree in trees.items():
        if is_test(rel):
            continue
        imported = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                    for a in n.names if ((n.module or "").split(".")[-1], a.name) in helpers}
        stem = Path(rel).stem
        for fn in _defs(tree):
            seen = set()
            for c in sorted(_own_calls(fn), key=lambda c: (c.lineno, c.col_offset)):
                argv, helper = _argv(c), _calls_helper(c, helpers, imported)
                where = f"{rel}:{c.lineno}"
                if argv is not None or helper or _name(c) in READERS - {"load", "loads", "safe_load"}:
                    key = ast.dump(c)
                    if key in seen:
                        rows.append(("repeat-call", where, f"{fn.name} repeats {ast.unparse(c)[:60]}"))
                    seen.add(key)
                if argv is not None:
                    inside = (stem, fn.name) in helpers
                    if helpers and not inside:
                        rows.append(("raw-subprocess", where, f"{fn.name} runs {argv.elts[0].value} outside the repo's helper"))
                    elif not any(k.arg in ("timeout", None) for k in c.keywords):
                        rows.append(("raw-subprocess", where, f"{fn.name} runs {argv.elts[0].value} with no timeout"))
                args = argv.elts if argv is not None else c.args if helper else []
                rows += [("fixed-branch", where, a.value) for a in args if isinstance(a, ast.Constant) and a.value in BRANCHES]
    return rows


def config_rows(trees, text, files):
    """direct-config-read and example-drift rows."""
    readers = {}
    for rel, tree in trees.items():
        if is_test(rel) or not any(_name(c) in READERS for c in _calls(tree)):
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and Path(n.value).suffix in CONFIG and " " not in n.value \
                    and any(w in Path(n.value).name for w in ("config", "settings", ".local.")):
                readers.setdefault(Path(n.value).name, {}).setdefault(rel, n.lineno)
    rows = []
    for name, where in readers.items():
        loaders = {rel for rel in where if "config" in Path(rel).stem
                   or any(isinstance(f, ast.FunctionDef) and f.name.startswith("load") for f in trees[rel].body)}
        if loaders:
            rows += [("direct-config-read", f"{rel}:{line}", f"reads {name} outside {', '.join(sorted(loaders))}")
                     for rel, line in where.items() if rel not in loaders]
    defaults = {}
    for rel, tree in trees.items():
        for n in tree.body:
            target = n.targets[0] if isinstance(n, ast.Assign) and len(n.targets) == 1 else getattr(n, "target", None)
            if isinstance(target, ast.Name) and target.id.endswith("DEFAULTS") and isinstance(n.value, ast.Dict) and not is_test(rel):
                try:
                    defaults[rel] = ast.literal_eval(n.value)
                except ValueError:
                    pass
    for rel in (f for f in files if f.endswith(".json") and "example" in Path(f).name):
        try:
            example = json.loads(text[rel])
        except ValueError:
            continue
        if not isinstance(example, dict) or not defaults:
            continue
        src, base = max(defaults.items(), key=lambda d: len(d[1].keys() & example.keys()))
        rows += [("example-drift", rel, f"{k} is {json.dumps(example[k])}, {src} has {json.dumps(base[k])}")
                 for k in sorted(example.keys() & base.keys()) if example[k] != base[k]]
    return rows


def weak_test_rows(trees, text):
    """absent-text and untested-refusal rows."""
    code = "\n".join(body for rel, body in text.items() if not is_test(rel))
    tests = "\n".join(body for rel, body in text.items() if is_test(rel))
    rows = []
    for rel, tree in trees.items():
        for c in (c for c in _calls(tree) if c.args):
            first = c.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value):
                continue  # shortcut: literal messages only, upgrade when a check can trace a message built at run time
            if is_test(rel) and _name(c) == "assertNotIn" and first.value not in code:
                rows.append(("absent-text", f"{rel}:{c.lineno}", first.value[:60]))
            elif not is_test(rel) and _name(c) in EXITS and first.value not in tests:
                rows.append(("untested-refusal", f"{rel}:{c.lineno}", first.value[:60]))
    return rows


def _dead_rows(rel, tree, seen, known):
    """unused-value, unused-method and unreachable rows of one tree. seen counts each word of the repo's text, known holds its class names."""
    rows = []
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list):
                end = next((i for i, st in enumerate(block[:-1]) if isinstance(st, (ast.Return, ast.Raise, ast.Break, ast.Continue))), None)
                if end is not None:
                    rows.append(("unreachable", f"{rel}:{block[end + 1].lineno}", f"after line {block[end].lineno}"))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            read = {x.id for x in ast.walk(node) if isinstance(x, ast.Name) and not isinstance(x.ctx, ast.Store)}
            shared = {name for x in ast.walk(node) if isinstance(x, (ast.Global, ast.Nonlocal)) for name in x.names}
            stack, sets = list(node.body), []
            while stack:
                st = stack.pop()
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                    continue
                targets = st.targets if isinstance(st, ast.Assign) else [st.target] if isinstance(st, ast.AnnAssign) and st.value else []
                sets += [t for t in targets if isinstance(t, ast.Name)]
                stack.extend(ast.iter_child_nodes(st))
            rows += [("unused-value", f"{rel}:{t.lineno}", t.id) for t in sets if t.id not in read | shared and not t.id.startswith("_")]
        if isinstance(node, ast.ClassDef) and not is_test(rel) and all(getattr(b, "id", getattr(b, "attr", "")) in known for b in node.bases):
            rows += [("unused-method", f"{rel}:{m.lineno}", f"{node.name}.{m.name}") for m in node.body
                     if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and not m.name.startswith("__") and seen[m.name] <= 1]
    return rows


def layout_rows(text, files, trees):
    """misplaced-test: a test file importing a test_ file, or a TestCase class in test_<name>.py that reads no name <name>.py defines at
    top level. unused-import: a name a .py file imports and never reads (__init__.py re-exports, so it is skipped).
    unused-value, unused-method and unreachable: see _dead_rows."""
    seen = collections.Counter(w for body in text.values() for w in WORD.findall(body))
    known = {n.name for t in trees.values() for n in ast.walk(t) if isinstance(n, ast.ClassDef)}
    tests = {Path(rel).stem for rel in trees if is_test(rel) and Path(rel).stem.startswith("test_")}
    defined = {Path(rel).stem: {n.name for n in t.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
               for rel, t in trees.items() if not is_test(rel)}
    rows = []
    for rel, tree in trees.items():
        stem, nodes, lines = Path(rel).stem, list(ast.walk(tree)), text[rel].splitlines()
        for n in nodes:
            mods = [n.module or ""] if isinstance(n, ast.ImportFrom) else [a.name for a in n.names] if isinstance(n, ast.Import) else []
            if hasattr(n, "lineno") and "noqa" in lines[n.lineno - 1]:
                continue
            rows += [("misplaced-test", f"{rel}:{n.lineno}", f"imports test file {m.split('.')[-1]}") for m in mods if m.split(".")[-1] in tests - {stem}]
        if stem.startswith("test_") and stem[5:] in defined:
            for cls in (c for c in tree.body if isinstance(c, ast.ClassDef) and any(getattr(b, "attr", getattr(b, "id", "")) == "TestCase" for b in c.bases)):
                read = {x.id for x in ast.walk(cls) if isinstance(x, ast.Name)} | {x.attr for x in ast.walk(cls) if isinstance(x, ast.Attribute)}
                if not read & (defined[stem[5:]] | {stem[5:]}):
                    rows.append(("misplaced-test", f"{rel}:{cls.lineno}", f"{cls.name} calls nothing from {stem[5:]}.py"))
        read = {x.id for x in nodes if isinstance(x, ast.Name)} | ({"setUpModule", "tearDownModule", "load_tests"} if is_test(rel) else set())
        bound = [(n.lineno, a.asname or a.name.split(".")[0]) for n in nodes if isinstance(n, (ast.Import, ast.ImportFrom))
                 and getattr(n, "module", "") != "__future__" and "noqa" not in lines[n.lineno - 1] for a in n.names if a.name != "*"]
        rows += [("unused-import", f"{rel}:{line}", name) for line, name in bound if name not in read and not rel.endswith("__init__.py")]
        rows += _dead_rows(rel, tree, seen, known)
    return rows


def architecture_rows(trees):
    """import-loop, upward-import, tool-spread and long-function rows, from the non-test .py trees. A module is named by its file
    stem, and a stem two files share is skipped, since an import of it cannot be told apart."""
    code = {rel: t for rel, t in trees.items() if not is_test(rel)}
    stems = collections.defaultdict(list)
    for rel in code:
        stems[Path(rel).stem].append(rel)
    edges = {rel: {stems[n][0] for n in _imported(t) if len(stems.get(n, ())) == 1 and stems[n][0] != rel} for rel, t in code.items()}
    rows = []
    for rel, deps in edges.items():
        rows += [("upward-import", rel, f"imports {d}") for d in sorted(deps) if LOW & set(Path(rel).parts[:-1]) and not LOW & set(Path(d).parts[:-1])]
    reach = {}
    for rel in edges:
        seen, stack = set(), [rel]
        while stack:
            for d in edges[stack.pop()] - seen:
                seen.add(d)
                stack.append(d)
        reach[rel] = seen
    done = set()
    for rel in sorted(edges):
        loop = sorted({rel} | {o for o in reach[rel] if rel in reach[o]})
        if len(loop) > 1 and not done & set(loop):
            done |= set(loop)
            rows.append(("import-loop", loop[0], "imports run in a loop through " + ", ".join(loop[1:])))
    tools = collections.defaultdict(set)
    for rel, tree in code.items():
        for c in _calls(tree):
            if _name(c) in SPAWN and c.args and isinstance(c.args[0], ast.List) and c.args[0].elts and isinstance(c.args[0].elts[0], ast.Constant):
                tools[str(c.args[0].elts[0].value)].add(rel)
        rows += [("long-function", f"{rel}:{fn.lineno}", f"{fn.name} is {fn.end_lineno - fn.lineno + 1} lines")
                 for fn in _defs(tree) if fn.end_lineno - fn.lineno + 1 > MAX_FUNC]
    rows += [("tool-spread", tool, f"run from {len(users)} files, first {sorted(users)[0]}") for tool, users in sorted(tools.items()) if len(users) >= MANY_FILES]
    return rows


def sweep(repo):
    files = tracked(repo)
    text = {rel: read(repo, rel) for rel in files}
    words = {rel: collections.Counter(WORD.findall(body)) for rel, body in text.items()}
    trees = {rel: t for rel in files if (rel.endswith(".py") or text[rel].startswith("#!/usr/bin/env python")) and (t := _tree(text[rel])) is not None}
    rows = []
    for rel in files:
        if Path(rel).suffix in DEFS and not is_test(rel):
            for m in DEFS[Path(rel).suffix].finditer(text[rel]):
                name = m.group(1)
                if name in RUNTIME or name.startswith("__"):
                    continue
                users = [o for o in files if o != rel and Path(o).suffix in CODE | {""} and name in words[o]]
                own = words[rel][name] > 1
                line = _line(text[rel], m.start())
                if not users and not own:
                    rows.append(("unused-def", f"{rel}:{line}", name))
                elif users and all(is_test(o) for o in users) and not own:
                    rows.append(("test-only", f"{rel}:{line}", name))
        if rel.endswith((".py", ".sh", ".md")) and not is_test(rel):
            base = Path(rel).name
            parent = rel.startswith(("scripts/", "docs/", "core/")) or "/scripts/" in rel or "/references/" in rel
            if parent and base not in ("SKILL.md", "README.md", "CLAUDE.md", "__init__.py"):
                named = re.compile(r"(?<![\w.-])%s(?!\w)" % re.escape(base))
                stem = re.escape(Path(base).stem)
                imported = re.compile(r"^[ \t]*(?:(?:import|from)[ \t]+(?:[\w.]+\.)?%s\b|from[ \t]+[\w.]+[ \t]+import[ \t]+[^\n]*\b%s\b)" % (stem, stem), re.M)
                refs = [o for o in files if o != rel and not is_test(o) and Path(base).stem in text[o]
                        and (named.search(text[o]) or (Path(o).suffix in (".py", ".sh", "") and imported.search(text[o])))]
                folder = Path(rel).parent.name
                built = [o for o in files if o != rel and Path(o).suffix in CODE and not is_test(o)
                         and all(re.search(r"""["']%s["']""" % re.escape(w), text[o]) for w in (folder, Path(base).stem))]
                if not refs and rel not in READS and not built:
                    rows.append(("orphan", rel, "nothing outside its own tests names it"))
        if Path(rel).suffix in CODE and not is_test(rel):
            rows.extend(("debt", f"{rel}:{_line(text[rel], m.start())}", m.group(1).strip()) for m in SHORTCUT.finditer(text[rel]))
    return (rows + call_rows(trees) + test_rows(text, set(files), trees) + guard_rows(text, files, trees) +
            stale_rows(repo, files, text) + near_copies(text, files) + layout_rows(text, files, trees) +
            call_shape_rows(trees) + config_rows(trees, text, files) + weak_test_rows(trees, text) +
            architecture_rows(trees) + fail_open_rows(text, files, trees) + dependency_rows(text, files))


def show(kind, where, detail):
    print(f"{kind:11} {quoted(where)}  {' '.join(detail.splitlines())}")  # one row, one line


def main(argv):
    repo = argv[1] if len(argv) > 1 else "."
    rows = sweep(repo)
    for row in rows:
        if row[0] not in LISTED:
            show(*row)
    names = git_tracked(repo)
    if not any(Path(f).suffix == ".py" for f in names):  # a Python repo prints nothing more than it did
        unread = collections.Counter(Path(f).suffix for f in names if Path(f).suffix in LANGUAGES and Path(f).suffix not in CODE)
        for suffix, n in sorted(unread.items()):
            print(cmd_gap.gap_line(f"architecture: skipped, {n} {suffix} files not parsed", f"read the {suffix} files by hand"))
    for listed in LISTED:
        mine = [r for r in rows if r[0] == listed]
        if mine:
            print(f"{listed}:")
            for row in mine:
                show(*row)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
