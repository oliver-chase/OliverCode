"""Call-shape, config and weak-test rows for sweep.py, found from the AST of every tracked .py file.

Kinds:
    repeat-call      a function that makes one identical git, gh, helper or open call twice
    raw-subprocess   a git or gh subprocess call outside the repo's helper (a scripts/lib function that runs ["git", *args]), or with no timeout
    fixed-branch     a literal main, master, origin/main or origin/master in a git call's arguments
    direct-config-read  a .py file that reads a config, settings or .local. file by name when a loader (a config module or a load* function) reads it too
    example-drift    a key of a tracked *example*.json whose value differs from a DEFAULTS dict in the code
    absent-text      an assertNotIn literal that no tracked file outside tests holds
    untested-refusal  a Refused, SystemExit or sys.exit message literal that no test contains
Tests: python3 -m unittest test_sweep_rows   (from this scripts/ folder)
"""

import ast
import json
from pathlib import Path

from _fleet import is_test

KINDS = ("repeat-call", "raw-subprocess", "fixed-branch", "direct-config-read", "example-drift", "absent-text", "untested-refusal")
BRANCHES = {"main", "master", "origin/main", "origin/master"}
SPAWN = {"run", "check_output", "check_call", "call", "Popen"}
READERS = {"open", "read_text", "read_bytes", "load", "loads", "safe_load"}
CONFIG = (".json", ".toml", ".yml", ".yaml")
EXITS = {"Refused", "SystemExit", "exit"}


def _name(call):
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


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


def _defs(tree):
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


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


def call_shape_rows(trees, helpers):
    """repeat-call, raw-subprocess and fixed-branch rows."""
    rows = []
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
        if is_test(rel) or not any(_name(c) in READERS for c in ast.walk(tree) if isinstance(c, ast.Call)):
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
        for c in (n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.args):
            first = c.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value):
                continue  # shortcut: literal messages only, upgrade when a check can trace a message built at run time
            if is_test(rel) and _name(c) == "assertNotIn" and first.value not in code:
                rows.append(("absent-text", f"{rel}:{c.lineno}", first.value[:60]))
            elif not is_test(rel) and _name(c) in EXITS and first.value not in tests:
                rows.append(("untested-refusal", f"{rel}:{c.lineno}", first.value[:60]))
    return rows


def rows(files, text):
    trees = {}
    for rel in files:
        if rel.endswith(".py"):
            try:
                trees[rel] = ast.parse(text[rel])
            except SyntaxError:
                pass
    return call_shape_rows(trees, _helpers(trees)) + config_rows(trees, text, files) + weak_test_rows(trees, text)
