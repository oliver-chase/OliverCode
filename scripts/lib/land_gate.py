"""The weakening gate: `weakening` refuses a commit that adds a skip or `|| true` to a test or validation file. Land asks it of the base it
rebased on and the drain of the merge base."""

from __future__ import annotations

import ast
import builtins
import re
import unicodedata
from collections import Counter
from pathlib import Path

from lib import gitfiles, local_config, owner_queue, policy, repo_gates, standard
from lib.limits import TEST_FILE

# shortcut: only the name both unittest and pytest collect by default; read the runner's config when a repo moves tests to another one
COLLECTED = re.compile(r"(^|/)test_[^/]*\.py$")
VALIDATION_FILE = re.compile(r"validat|\.githooks/|\.github/workflows/")
SKIP = re.compile(r"@(?:unittest\.|pytest\.mark\.)?skip|\bskip(?:Test|If|Unless)?\(|\.skip\(|\bx(?:it|describe|test)\(|\bmark\.(?:skip|xfail)"
                  r"|\bSkipTest\b|\bexpectedFailure\b|\.xfail\(|\.Skip(?:f|Now)?\("
                  r"|@(?:Disabled|Ignore)\b|\[Ignore\b|^\s*#\[ignore\s*(?:\]|=)|\bSkip\s*=|\bskip\s+[\"':]|\bpending\s+[\"\']|\bmarkTest(?:Skipped|Incomplete)\(|\bXCTSkip|\.disabled\(")
OR_TRUE = re.compile(r"\|\|\s*true\b")
NOT_ALLOWED = "adds a test file not on the repo's tests.allow list"
# A stop function of a shell script holds only these statements, and only its guards may swallow a result (#1665)
SHELL_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
SHELL_VAR = rf'"\$(?:{SHELL_NAME}|\{{{SHELL_NAME}\}}|[1-9]|@)"'
SHELL_TARGET = rf'(?:[0-9]+|"\$!"|{SHELL_VAR})'
STOP_OPENER = re.compile(rf"({SHELL_NAME})\(\) \{{(?=[ \t]|$)")
STOP_STATEMENT = re.compile(
    rf"(?:(?P<guard>kill[ \t]+-(?:TERM|KILL|INT|HUP|STOP|CONT|15|9|2|1)(?:[ \t]+{SHELL_TARGET})+(?:[ \t]+(?:2>/dev/null|>/dev/null|2>&1))*[ \t]*\|\|[ \t]*true)"
    rf"|local(?P<local>(?:[ \t]+{SHELL_NAME})+)"
    rf"|for[ \t]+(?P<loop>{SHELL_NAME})[ \t]+in(?:[ \t]+(?:{SHELL_VAR}|\$\(pgrep[ \t]+-P[ \t]+{SHELL_TARGET}[ \t]+2>/dev/null\)))+"
    rf"|(?P<done>done)|sleep[ \t]+[0-9]+|(?P<call>{SHELL_NAME})(?:[ \t]+{SHELL_VAR})*)[ \t]*(?:;|$)")
SHELL_SHEBANG = re.compile(r"#![ \t]*(?:\S*/)?(?:env[ \t]+)?(?:ba|da)?sh(?![\w.-])")


def _changed_lines(diff: str) -> list[tuple[str, int, str, str, int]]:
    """(path, line, sign, text, was) for each changed line of a zero-context diff. The line is its number in the file after the commit, so a
    removed line names the spot it left. `was` is a removed line's number in the file before the commit, and 0 for an added one."""
    rows, old, path, new, was, header = [], "", "", 0, 0, False
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            header = True
        elif header and raw.startswith("--- "):
            old = raw[6:].removesuffix("\t") if raw.startswith("--- a/") else ""
        elif header and raw.startswith("+++ "):
            path = raw[6:].removesuffix("\t") if raw.startswith("+++ b/") else old
        elif raw.startswith("@@"):
            header, new = False, max(1, int(re.search(r"\+(\d+)", raw).group(1)))  # git writes +0 for a removal before line 1
            was = int(re.search(r"-(\d+)", raw).group(1))
        elif raw.startswith("+"):
            rows.append((path, new, "+", raw[1:], 0))
            new += 1
        elif raw.startswith("-"):
            rows.append((path, new, "-", raw[1:], was))
            was += 1
    return rows


def _parsed(source: str) -> ast.Module | None:
    """The tree of a Python source that parses and holds no star import, else None."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    return None if any(isinstance(node, ast.alias) and node.name == "*" for node in ast.walk(tree)) else tree


def _bindings(tree: ast.Module, word: str) -> list[ast.AST]:
    """Each node of the tree that binds, deletes or declares `word`."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            bound = [] if isinstance(node.ctx, ast.Load) else [node.id]
        elif isinstance(node, ast.alias):
            bound = [node.asname or node.name.split(".")[0]]
        elif isinstance(node, ast.keyword):  # a call's keyword argument binds nothing here
            continue
        else:
            bound = [getattr(node, field, None) for field in ("name", "arg", "rest")] + list(getattr(node, "names", []))
        if word in bound:
            found.append(node)
    return found


def _decorated(tree: ast.Module) -> dict[int, str]:
    """{line: qualified name} of the decorators of each class or function that shares its qualified name with no other."""
    names, lines, todo = Counter(), {}, [("", tree)]
    while todo:
        prefix, node = todo.pop()
        for child in ast.iter_child_nodes(node):
            inner = prefix
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = f"{prefix}{child.name}::"
                names[inner] += 1
                lines.update({decorator.lineno: inner for decorator in child.decorator_list})
            todo.append((inner, child))
    return {line: name for line, name in lines.items() if names[name] == 1}


def _follows_re_export(wt: Path, since: str, path: str, gone: tuple[int, str], came: tuple[int, str]) -> bool:
    """Whether skip decorator `came` (line, text) is `gone` calling `name` from the module the old one only re-exported it from."""
    old, new = gone[1], came[1]
    # (a, b, name) when each line is a whole one-line decorator and `new` is `old` with one `a.name` outside every string become `b.name`
    x, y = re.split(r"(\w+)", old), re.split(r"(\w+)", new)
    changed = [i for i, (p, q) in enumerate(zip(x, y)) if p != q]
    if len(x) != len(y) or len(changed) != 1 or not old.lstrip().startswith("@"):
        return False
    i = changed[0]
    column = len("".join(x[:i]).lstrip().encode())  # ast counts columns in bytes
    names = []
    for line, word in ((old, x[i]), (new, y[i])):
        try:
            swap_tree = ast.parse(f"{line.strip()}\ndef _(): pass")  # a decorator that runs on to another line does not parse
        except (SyntaxError, ValueError):
            return False
        quoted = {id(inner) for node in ast.walk(swap_tree) if type(node).__name__ in ("JoinedStr", "TemplateStr") for inner in ast.walk(node)}
        names.append([node.attr for node in ast.walk(swap_tree) if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                      and (node.value.id, node.value.lineno, node.value.col_offset) == (word, 1, column) and id(node) not in quoted])
    if not (names[0] and names[0] == names[1]):
        return False
    words, name = (x[i], y[i]), names[0][0]
    sides = []
    for rev, (number, text), word in zip((since, "HEAD"), (gone, came), words):
        source = gitfiles.run(wt, "show", f"{rev}:{path}").stdout
        tree = _parsed(source)
        if tree is None or source.split("\n")[number - 1:number] != [text]:
            return False
        # the module `word` names, when each of its bindings is a top-level `import module as word`, alias optional
        top = {id(alias): alias.name for stmt in tree.body if isinstance(stmt, ast.Import)
               for alias in stmt.names if alias.asname or "." not in alias.name}
        modules = {top.get(id(node)) for node in _bindings(tree, word)}
        sides.append((_decorated(tree).get(number), modules.pop() if len(modules) == 1 else None))
    (was, a), (now, b) = sides
    if not (was and was == now and a and b):
        return False

    def module_files(paths: list[str], module: str) -> list[str]:
        """The paths that are module `module`: its file or its package, under any folder."""
        stem = "/" + module.replace(".", "/")
        return [p for p in paths if f"/{p}".endswith((f"{stem}.py", f"{stem}/__init__.py"))]

    base, head = (gitfiles.run(wt, "ls-tree", "-r", "-z", "--name-only", rev).stdout.split("\0") for rev in (since, "HEAD"))
    exporters, defining = module_files(base, a), module_files(base, b)
    if len(exporters) != 1 or len(defining) != 1 or defining != module_files(head, b):
        return False
    tree = _parsed(gitfiles.run(wt, "show", f"{since}:{exporters[0]}").stdout)
    if tree is None:
        return False
    exports = {id(alias) for stmt in tree.body if isinstance(stmt, ast.ImportFrom) and not stmt.level and stmt.module == b
               for alias in stmt.names if alias.name == name and alias.asname in (None, name)}
    bound = _bindings(tree, name)
    return bool(bound) and all(id(node) in exports for node in bound)


def _followed_skips(wt: Path, since: str, rows: list[tuple[str, int, str, str, int]]) -> set[tuple[str, int]]:
    """(path, line) of each added skip decorator in a Python test file that only follows a removed re-export. It takes the place of a removed
    line of its own hunk, and a removed line pays for one added line."""
    added = {(path, line) for path, line, sign, _, _ in rows if sign == "+"}
    spare = [row for row in rows if row[2] == "-" and SKIP.search(row[3])]
    followed = set()
    for path, line, sign, text, _ in rows:
        if sign != "+" or not (path.endswith(".py") and TEST_FILE.search(path) and SKIP.search(text)):
            continue
        start = line  # a zero-context hunk's added lines are consecutive, and its removed rows name the first of them
        while (path, start - 1) in added:
            start -= 1
        paid = next((row for row in spare if row[:2] == (path, start) and _follows_re_export(wt, since, path, (row[4], row[3]), (line, text))), None)
        if paid:
            spare.remove(paid)
            followed.add((path, line))
    return followed


def _moved_skips(rows: list[tuple[str, int, str, str, int]], changed: list[list[str]]) -> set[tuple[str, int]]:
    """(path, line) of each added skip in a new test file that a deleted test file held: each deleted copy of the line pays for one."""
    status = {path: letter for letter, path in changed}
    spare = Counter(text.strip() for path, _, sign, text, _ in rows
                    if sign == "-" and status.get(path) == "D" and TEST_FILE.search(path) and SKIP.search(text))
    moved = set()
    for path, line, sign, text, _ in rows:
        if sign == "+" and status.get(path) == "A" and COLLECTED.search(path) and spare[text.strip()]:
            spare[text.strip()] -= 1
            moved.add((path, line))
    return moved


def _shares_skip(path: str, line: int, before: str, after: dict[str, str], removed: set[int]) -> bool:
    """Whether added line `line` of test file `path` only names a skip that two or more removed decorators held, and each use of the name takes the
    place of one of them. `after` holds the commit's Python files and `removed` the numbers of the lines it takes out of `path`."""
    tree, old = _parsed(after[path]), _parsed(before)
    assign = next((node for node in tree.body if node.lineno == line), None) if tree and old else None
    if not (isinstance(assign, ast.Assign) and len(assign.targets) == 1 and isinstance(assign.targets[0], ast.Name)):
        return False
    name, call, lines = assign.targets[0].id, assign.value, after[path].split("\n")
    if assign.col_offset or assign.end_lineno != line or lines[line - 1].encode()[assign.end_col_offset:].strip():
        return False
    if not (isinstance(call, ast.Call) and ast.unparse(call.func) == "unittest.skipUnless") or any(isinstance(n, ast.NamedExpr) for n in ast.walk(call)):
        return False
    if hasattr(builtins, name) or name in ("pytestmark", "load_tests") or name.startswith(("test", "setUp", "tearDown")) or name[:2] == name[-2:] == "__":
        return False
    word = re.compile(rf"\b{name}\b")
    if word.search(unicodedata.normalize("NFKC", before)):  # Python reads an identifier in this form
        return False
    imports = {id(alias) for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom)) and node.end_lineno < line for alias in node.names}
    # the names `call` reads that no lambda or comprehension inside it binds
    inner = set()
    for node in ast.walk(call):
        if isinstance(node, ast.Lambda):
            shadowed, parts = {arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)}, [node.body]
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            shadowed = {name.id for loop in node.generators for name in ast.walk(loop.target) if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)}
            parts = [part for part in ast.iter_child_nodes(node) if not isinstance(part, ast.comprehension)]
            for i, loop in enumerate(node.generators):
                parts += [loop.target, *loop.ifs, *([loop.iter] if i else [])]  # the first iterable is read outside
        else:
            continue
        inner |= {id(name) for part in parts for name in ast.walk(part) if isinstance(name, ast.Name) and name.id in shadowed}
    outside = {node.id for node in ast.walk(call) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and id(node) not in inner}
    for read in outside:
        bound = _bindings(tree, read)
        if not (len(bound) == 1 and id(bound[0]) in imports if bound else hasattr(builtins, read)):
            return False
    uses = []
    for other, source in after.items():
        for number, text in enumerate(unicodedata.normalize("NFKC", source).split("\n"), 1):
            if word.search(text) and (other, number) != (path, line):
                if other != path or lines[number - 1].strip() != f"@{name}":
                    return False
                uses.append(number)
    if len(uses) < 2 or min(uses) < line:
        return False
    decorators = {d.lineno: d for node in ast.walk(old) for d in getattr(node, "decorator_list", [])}
    held = before.split("\n")
    spare = Counter(owner for number, owner in _decorated(old).items()
                    if number in removed and decorators[number].end_lineno == number and held[number - 1].lstrip().startswith("@")
                    and ast.dump(decorators[number]) == ast.dump(call))
    owners = _decorated(tree)
    taken = Counter(owners.get(number) for number in uses)  # None, a line that decorates nothing or a name two share, is never spare
    if taken - spare:
        return False
    span = [(min(n.lineno for n in [node, *getattr(node, "decorator_list", [])]), node) for node in tree.body]
    span = [(start, node) for start, node in span if line < start <= max(uses)]
    return span[0][0] == line + 1 and all(isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) for _, node in span)


def _shared_skips(wt: Path, since: str, rows: list[tuple[str, int, str, str, int]], changed: list[list[str]]) -> set[tuple[str, int]]:
    """(path, line) of each added line in a Python test file that only gives repeated skips one name."""
    asked = [(path, line) for path, line, sign, text, _ in rows
             if sign == "+" and path.endswith(".py") and TEST_FILE.search(path) and SKIP.search(text)]
    if not asked:
        return set()
    after = {p: gitfiles.run(wt, "show", f"HEAD:{p}").stdout for s, p in changed if s != "D" and p.endswith(".py")}
    return {(path, line) for path, line in asked if path in after and _shares_skip(
        path, line, gitfiles.run(wt, "show", f"{since}:{path}").stdout, after, {was for p, _, sign, _, was in rows if p == path and sign == "-"})}


def _definitions(source: str, name: str) -> int:
    """How often the lines of a shell script define a function or an alias called `name`."""
    joined = source.replace("\\\n", "")
    functions = re.findall(rf"(?<![\w-]){name}[ \t]*\([ \t]*\)|(?<![\w-])function[ \t]+{name}(?![\w-])", joined)
    aliases = re.findall(rf"\balias\b.*?(?<![\w-]){name}=", re.sub(r"[\"'\\]", "", joined))
    return len(functions) + len(aliases)


def _stop_body(lines: list[str], first: int, column: int) -> tuple[list[int], set[str]] | None:
    """(the line number of each guard, the names called) of the function whose body starts at `column` of lines[first], when it holds only what a
    stop function may and closes with a brace that only a comment follows. Else None."""
    guards, calls, local, depth, looping = [], set(), set(), 0, False
    for i in range(first, len(lines)):
        if "\\" in lines[i]:
            return None
        rest = lines[i][column if i == first else 0:].lstrip(" \t")
        if i > first and rest.startswith("#"):
            continue
        while rest:
            if looping:  # a for loop's `do` comes next
                do = re.match(r"do(?:[ \t]+|$)", rest)
                if not do:
                    return None
                looping, depth, rest = False, depth + 1, rest[do.end():]
                continue
            if rest.startswith("}"):
                return (guards, calls) if not depth and re.fullmatch(r"\}(?:[ \t]+#.*|[ \t]*)", rest) else None
            found = STOP_STATEMENT.match(rest)
            if not found:
                return None
            if found["guard"]:
                guards.append(i + 1)
            elif found["local"]:
                local.update(found["local"].split())
            elif found["loop"]:
                if found["loop"] not in local:
                    return None
                looping = True
            elif found["done"]:
                depth -= 1
                if depth < 0:
                    return None
            elif found["call"]:
                calls.add(found["call"])
            rest = rest[found.end():].lstrip(" \t")
    return None


def _stop_guards(path: str, source: str) -> set[int]:
    """The numbers of the lines of a shell validation script on which each `|| true` ends a guard in a stop function.
    shortcut: a definition from a sourced file, eval or PATH is not seen, nor an opener inside an earlier open quote or heredoc; parse the shell when
    one hides a result."""
    shell = SHELL_SHEBANG.match(source) if source.startswith("#!") else path.endswith((".sh", ".bash"))
    if not shell or TEST_FILE.search(path) or "workflows/" in path or re.search("[\r\0\x0b\x0c\x1c-\x1e\x85\u2028\u2029]", source):
        return set()
    if any(_definitions(source, name) for name in ("kill", "pgrep", "sleep", "true", "local")):
        return set()
    lines, functions = source.split("\n"), {}
    for i, line in enumerate(lines):
        opener = STOP_OPENER.match(line)
        if not opener or _definitions(source, opener[1]) != 1:
            continue
        # the line may join the one before. A stop function's own lines hold no # and end in no operator, so only its opener needs this check
        above = next((text.rstrip() for text in reversed(lines[:i]) if text.strip() and not text.lstrip().startswith("#")), "")
        body = None if "#" in above or above.endswith(("\\", "|", "|&", "&&")) else _stop_body(lines, i, opener.end())
        if body:
            functions[opener[1]] = body
    while lost := [name for name, (_, calls) in functions.items() if calls - functions.keys()]:
        for name in lost:
            del functions[name]
    guards = Counter(number for numbers, _ in functions.values() for number in numbers)
    return {number for number, count in guards.items() if count == len(OR_TRUE.findall(lines[number - 1]))}


def _guards(wt: Path, since: str, rows: list[tuple[str, int, str, str, int]], changed: list[list[str]]) -> tuple[set[tuple[str, int]], list[str]]:
    """((path, line) of each guard line the changed validation scripts hold after the commit, the refusal of each kept line that was a guard before
    it and is none now)."""
    guarded, found = set(), []
    for _, path in changed:
        if not VALIDATION_FILE.search(path):
            continue
        before, after = (gitfiles.run(wt, "show", f"{rev}:{path}", text=False).stdout.decode(errors="replace") for rev in (since, "HEAD"))
        was, now = _stop_guards(path, before), _stop_guards(path, after)
        gone = {number for p, _, sign, _, number in rows if p == path and sign == "-"}
        came = {number for p, number, sign, _, _ in rows if p == path and sign == "+"}
        # the lines the diff keeps pair up in order
        kept = zip(*([n for n in range(1, source.count("\n") + 2) if n not in changes] for source, changes in ((before, gone), (after, came))))
        found += [f"{path}:{new} keeps || true where it no longer ends a stop function's guard" for old, new in kept if old in was and new not in now]
        guarded |= {(path, number) for number in now}
    return guarded, found


def weakened(rows: list[tuple[str, int, str, str, int]], followed: set[tuple[str, int]] = frozenset(),
             guarded: set[tuple[str, int]] = frozenset(), added: frozenset[str] = frozenset(),
             allowed: set[str] | None = None, approved: set[str] = frozenset(), exempt: frozenset[str] = frozenset()) -> list[str]:
    """What in a commit weakens a test, each as `file:line reason` or `file reason`: a skip added to a test file, or `|| true` added to a test
    or validation file. `followed` holds the (file, line) of each added skip that only follows a removed re-export, names repeated skips once or
    moved with its file, and `guarded` that of each line whose every `|| true` ends a guard in a stop function. Neither is counted. `added` holds
    the path of each test file this commit adds, and `allowed` is None for a repo whose policy sets no `tests.allow`, else the paths it allows;
    any other path in `added` is named and refused. `exempt` holds the .githooks/ files that equal a shipped hook template, where `|| true` passes. `approved` holds the files where the owner approved one added skip, and the first skip in each passes. A repo whose policy declares a "kind" of "skills" or "files" and sets no `tests.allow` of
    its own reaches this as `allowed=set()` (policy.load fills in that kind's default), so it refuses every added test file with no key to set."""
    found = []
    for path, line, sign, text, _ in rows:
        test = TEST_FILE.search(path)
        if sign == "+" and test and SKIP.search(text) and (path, line) not in followed:
            if path in approved:
                approved = approved - {path}
                continue
            found.append(f"{path}:{line} {standard.SKIP_ADDED}")
        if sign == "+" and (test or VALIDATION_FILE.search(path)) and OR_TRUE.search(text) and (path, line) not in guarded and path not in exempt:
            found.append(f"{path}:{line} {standard.OR_TRUE_ADDED}")
    if allowed is not None:
        found += [f"{path} {NOT_ALLOWED}" for path in sorted(added) if path not in allowed]
    return found


def _shipped_hooks(wt: Path, rows: list[tuple[str, int, str, str, int]]) -> frozenset[str]:
    """The .githooks/ files with an added `|| true` whose content at HEAD is byte for byte a template OliverCode ships."""
    paths = {path for path, _, sign, text, _ in rows if sign == "+" and path.startswith(".githooks/") and OR_TRUE.search(text)}
    if not paths:
        return frozenset()
    templates = repo_gates.hook_templates(local_config.OC_ROOT)
    shipped = [(templates / name).read_bytes() for name in repo_gates.HOOK_FILES if (templates / name).is_file()]
    return frozenset(path for path in paths if gitfiles.run(wt, "show", f"HEAD:{path}", text=False).stdout in shipped)


def weakening(wt: Path, since: str, story: int = 0) -> str:
    """The refusal of the commit since `since` for a weakened test, or "". The drain's loop asks it of the merge base before the reader, and
    land asks it of the base it rebased on. The owner's approved skips for `story` pass."""
    fields = gitfiles.run(wt, "-c", "core.quotepath=false", "diff", "--no-renames", "--name-status", "-z", since, "HEAD").stdout.split("\0")
    changed = [list(pair) for pair in zip(fields[0::2], fields[1::2])]
    diff = gitfiles.run(wt, "-c", "core.quotepath=false", "diff", "--no-renames", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", "-U0", since, "HEAD").stdout
    if quoted := sorted({raw[4:] for raw in diff.splitlines() if raw.startswith(('--- "', '+++ "'))}):
        return f"Refused: a file name git quotes cannot be checked for a weakened test, so nothing landed: {'; '.join(quoted)}."
    rows = _changed_lines(diff)
    guarded, unguarded = _guards(wt, since, rows, changed)
    followed = _followed_skips(wt, since, rows) | _shared_skips(wt, since, rows, changed) | _moved_skips(rows, changed)
    added = frozenset(path for status, path in changed if status == "A" and TEST_FILE.search(path))
    allowed = policy.tests_allow(policy.load(wt))
    common = gitfiles.run(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    repo = (Path(common).parent if common else wt).name  # the name a story's owner line carries as its repo
    found = unguarded + weakened(rows, followed, guarded, added, allowed, owner_queue.skip_allowed(story, repo), _shipped_hooks(wt, rows))
    return f"Refused: {standard.WEAKENS}, so nothing landed: {'; '.join(found)}." if found else ""
