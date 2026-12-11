"""The weakening gate: `weakening` refuses a commit that adds a skip or `|| true` to a test or removes its assertions without removing code, and
names the tests a story's Removes tests line lets it delete whole. Land asks it of the base it rebased on and the drain of the merge base."""

from __future__ import annotations

import ast
import builtins
import re
import unicodedata
from collections import Counter
from pathlib import Path

from lib import gitfiles, intake, limits
from lib.limits import TEST_FILE

# shortcut: only the name both unittest and pytest collect by default; read the runner's config when a repo moves tests to another one
COLLECTED = re.compile(r"(^|/)test_[^/]*\.py$")
VALIDATION_FILE = re.compile(r"validat|\.githooks/|\.github/workflows/")
SKIP = re.compile(r"@(?:unittest\.|pytest\.mark\.)?skip|\bskip(?:Test|If|Unless)?\(|\.skip\(|\bx(?:it|describe|test)\(|mark\.xfail")
OR_TRUE = re.compile(r"\|\|\s*true\b")
ASSERT = re.compile(r"\bassert\w*\(|\bassert\s|\bexpect\(")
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
            old = raw[6:] if raw.startswith("--- a/") else ""
        elif header and raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else old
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


def test_functions(source: str) -> dict[str, tuple[int, int]] | None:
    """{`name` or `Class::name`: (first line, last line)} of each function in a Python file, decorators included. None when it does not parse."""
    try:
        todo = [("", ast.parse(source))]
    except (SyntaxError, ValueError):
        return None
    found = {}
    while todo:
        prefix, node = todo.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[prefix + child.name] = (min(n.lineno for n in [child, *child.decorator_list]), child.end_lineno)
            else:
                todo.append((f"{prefix}{child.name}::" if isinstance(child, ast.ClassDef) else prefix, child))
    return found


JS_TEST = re.compile(r"""\b(?:test|it)(?:\.\w+)*\(\s*(['"`])(.*?)\1""")


def _js_tests(source: str) -> dict[str, tuple[int, int]]:
    """{name: (line, line)} of each node test( or it( call."""
    lines = enumerate(source.split("\n"), 1)
    return {m.group(2): (n, n) for n, text in lines for m in JS_TEST.finditer(text)}


def _is_js(path: str) -> bool:
    return path.endswith((".js", ".mjs", ".cjs", ".ts"))


def _parser(path: str):
    return _js_tests if _is_js(path) else test_functions


def _answering(name: str, old: dict, new: dict) -> tuple[list[str], list[str]]:
    return tuple([q for q in found if q == name or q.endswith(f"::{name}")] for found in (old, new))


def _removed_whole(wt: Path, since: str, declared: list[str]) -> tuple[list[str], dict[str, set[int]]]:
    """(the declared tests this commit deletes whole, {file: the base line numbers of the assertions in them}). A test is deleted whole
    when exactly one function on the base answers to its name, none in the commit does and the commit adds none of its bare name, so a test that
    stays, moves to another class or shares its name excuses nothing; `Class::name` tells two of one name apart.
    A JavaScript file is read for test names only."""
    gone, excused = [], {}
    for entry in declared:
        path, _, name = entry.partition("::")
        before = gitfiles.run(wt, "show", f"{since}:{path}").stdout
        parse, name = _parser(path), name.strip('"') if _is_js(path) else name
        after = gitfiles.run(wt, "show", f"HEAD:{path}").stdout  # a deleted file reads as empty
        old, new = parse(before), parse(after)
        if old is None or new is None:
            continue
        was, left = _answering(name, old, new)
        if len(was) != 1 or left or any(q.split("::")[-1] == was[0].split("::")[-1] for q in new.keys() - old.keys()):
            continue
        first, last = old[was[0]]
        lines = before.split("\n")
        gone.append(entry)
        excused.setdefault(path, set()).update(n for n in range(first, last + 1) if ASSERT.search(lines[n - 1]))
    for path in excused:  # a file deleted whole with every test named takes its helpers' assertions too (#1956)
        old = _parser(path)(gitfiles.run(wt, "show", f"{since}:{path}").stdout)
        named = {e.partition("::")[2].strip('"') for e in gone if e.startswith(f"{path}::")}
        every = all(any(q == n or q.endswith(f"::{n}") for n in named)
                    for q in old or () if _is_js(path) or q.split("::")[-1].startswith("test"))
        if not gitfiles.run(wt, "show", f"HEAD:{path}").stdout and every:
            lines = gitfiles.run(wt, "show", f"{since}:{path}").stdout.split("\n")
            excused[path] = {n for n, text in enumerate(lines, 1) if ASSERT.search(text)}
    return gone, excused


def _cut_assertions(wt: Path, since: str, declared: list[str], rows: list[tuple[str, int, str, str, int]]) -> dict[str, set[int]]:
    """{file: the base line of the assertion each `Removes assertions: file::test` entry lets go}. An entry excuses the first assertion
    the diff removes from that test whose statement it does not add back, else the first it removes, so a split test's moved lines leave
    the dropped one excused (#2425), only when one function answers to its name on the base and still does at HEAD; a second removal is refused.
    shortcut: Python files only, one assertion per entry; upgrade when a story must cut several from one test, by naming the entry twice."""
    excused = {}
    for entry in declared:
        path, _, name = entry.partition("::")
        old, new = (test_functions(gitfiles.run(wt, "show", f"{rev}:{path}").stdout)
                    for rev in (since, "HEAD"))
        if old is None or new is None:
            continue
        was, left = _answering(name, old, new)
        if len(was) != 1 or len(left) != 1:
            continue
        first, last = old[was[0]]
        taken = excused.setdefault(path, set())
        back = {text.strip() for _, _, sign, text, _ in rows if sign == "+"}
        cuts = [(text.strip() in back, n) for p, _, sign, text, n in rows if p == path and sign == "-" and first <= n <= last and ASSERT.search(text) and n not in taken]
        cut = min(cuts, key=lambda cut: cut[0], default=(False, None))[1]
        if cut:
            taken.add(cut)
    return excused


def _asserting(sources: dict[str, str]) -> list[tuple[str, tuple[str, str], list[int]]]:
    """(path, key, assertion line numbers) of each statement holding an assertion in the Python sources that parse. A line belongs to the innermost
    statement around it. The key is the statement's whole lines without their indentation, and its syntax tree, so indentation inside a string
    still counts."""
    found = []
    for path, source in sources.items():
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        lines, owner, held = source.split("\n"), {}, {}
        for node in ast.walk(tree):  # breadth first, so an inner statement takes its lines from the one around it
            if isinstance(node, ast.stmt):
                owner.update(dict.fromkeys(range(node.lineno, node.end_lineno + 1), node))
        for number, node in sorted(owner.items()):
            if ASSERT.search(lines[number - 1]):
                held.setdefault(node, []).append(number)
        for node, numbers in held.items():
            text = "\n".join(line.strip() for line in lines[node.lineno - 1:node.end_lineno])
            found.append((path, (text, ast.dump(node)), numbers))
    return found


def _renamed(old: tuple[str, str], new: tuple[str, str], was: set[str], made: set[str]) -> bool:
    """Whether statement key `new` is `old` with nothing changed but words in `was` that became words in `made`. Empty sets mean equal keys."""
    for a, b in zip(old, new):
        if a != b:
            x, y = re.split(r"(\w+)", a), re.split(r"(\w+)", b)
            if len(x) != len(y) or any(p != q and not (p in was and q in made) for p, q in zip(x, y)):
                return False
    return True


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


def _imported(tree: ast.Module, word: str) -> str | None:
    """The module `word` names, when each of its bindings is a top-level `import module as word`, alias optional. Else None."""
    top = {id(alias): alias.name for stmt in tree.body if isinstance(stmt, ast.Import)
           for alias in stmt.names if alias.asname or "." not in alias.name}
    modules = {top.get(id(node)) for node in _bindings(tree, word)}
    return modules.pop() if len(modules) == 1 else None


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


def _swapped(old: str, new: str) -> tuple[str, str, str] | None:
    """(a, b, name) when each line is a whole one-line decorator and `new` is `old` with one `a.name` outside every string become `b.name`."""
    x, y = re.split(r"(\w+)", old), re.split(r"(\w+)", new)
    changed = [i for i, (p, q) in enumerate(zip(x, y)) if p != q]
    if len(x) != len(y) or len(changed) != 1 or not old.lstrip().startswith("@"):
        return None
    i = changed[0]
    column = len("".join(x[:i]).lstrip().encode())  # ast counts columns in bytes
    names = []
    for line, word in ((old, x[i]), (new, y[i])):
        try:
            tree = ast.parse(f"{line.strip()}\ndef _(): pass")  # a decorator that runs on to another line does not parse
        except (SyntaxError, ValueError):
            return None
        quoted = {id(inner) for node in ast.walk(tree) if type(node).__name__ in ("JoinedStr", "TemplateStr") for inner in ast.walk(node)}
        names.append([node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                      and (node.value.id, node.value.lineno, node.value.col_offset) == (word, 1, column) and id(node) not in quoted])
    return (x[i], y[i], names[0][0]) if names[0] and names[0] == names[1] else None


def _module_files(paths: list[str], module: str) -> list[str]:
    """The paths that are module `module`: its file or its package, under any folder."""
    stem = "/" + module.replace(".", "/")
    return [path for path in paths if f"/{path}".endswith((f"{stem}.py", f"{stem}/__init__.py"))]


def _follows_re_export(wt: Path, since: str, path: str, gone: tuple[int, str], came: tuple[int, str]) -> bool:
    """Whether skip decorator `came` (line, text) is `gone` calling `name` from the module the old one only re-exported it from."""
    swap = _swapped(gone[1], came[1])
    if not swap:
        return False
    *words, name = swap
    sides = []
    for rev, (number, text), word in zip((since, "HEAD"), (gone, came), words):
        source = gitfiles.run(wt, "show", f"{rev}:{path}").stdout
        tree = _parsed(source)
        if tree is None or source.split("\n")[number - 1:number] != [text]:
            return False
        sides.append((_decorated(tree).get(number), _imported(tree, word)))
    (was, a), (now, b) = sides
    if not (was and was == now and a and b):
        return False
    base, head = (gitfiles.run(wt, "ls-tree", "-r", "-z", "--name-only", rev).stdout.split("\0") for rev in (since, "HEAD"))
    exporters, defining = _module_files(base, a), _module_files(base, b)
    if len(exporters) != 1 or len(defining) != 1 or defining != _module_files(head, b):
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


def _outside_names(call: ast.expr) -> set[str]:
    """The names an expression reads that no lambda or comprehension inside it binds."""
    inner = set()
    for node in ast.walk(call):
        if isinstance(node, ast.Lambda):
            bound, parts = {arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)}, [node.body]
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            bound = {name.id for loop in node.generators for name in ast.walk(loop.target) if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)}
            parts = [part for part in ast.iter_child_nodes(node) if not isinstance(part, ast.comprehension)]
            for i, loop in enumerate(node.generators):
                parts += [loop.target, *loop.ifs, *([loop.iter] if i else [])]  # the first iterable is read outside
        else:
            continue
        inner |= {id(name) for part in parts for name in ast.walk(part) if isinstance(name, ast.Name) and name.id in bound}
    return {node.id for node in ast.walk(call) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and id(node) not in inner}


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
    for read in _outside_names(call):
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


def _entries(path: str, olds: list[int], before: dict[str, str] | None, after: dict[str, str] | None, area: list[str]) -> str:
    """The story lines that excuse the tests holding the base lines `olds` of `path`, each with the count of assertions it cuts, in the form the gate reads,
    and the Files area line when the area omits `path`, or "" when the file does not parse.
    A test gone from the file is a `Removes tests` entry and one that stays is `Removes assertions`; a renamed test excuses nothing."""
    old = test_functions((before or {}).get(path, ""))
    new = test_functions((after or {}).get(path, ""))
    if old is None or new is None:
        return ""
    names = Counter(min((q for q, (a, b) in old.items() if a <= n <= b), key=lambda q: old[q][1] - old[q][0], default="") for n in olds)
    entries = [f"`Removes {'assertions' if q in new else 'tests'}: {path}::{q}` ({names[q]} assertion(s))" for q in sorted(names) if q]
    note = f"; add {path} to the Files area" if path not in area else ""
    return f"; add to the story: {', '.join(entries)} (a renamed test excuses nothing){note}" if entries else ""


def weakened(rows: list[tuple[str, int, str, str, int]], excused: dict[str, set[int]] | None = None,
             before: dict[str, str] | None = None, added: dict[str, str] | None = None, after: dict[str, str] | None = None,
             modules: tuple[set[str], set[str]] = (frozenset(), frozenset()), followed: set[tuple[str, int]] = frozenset(),
             guarded: set[tuple[str, int]] = frozenset(), area: list[str] = ()) -> list[str]:
    """What in a commit weakens a test, each as `file:line reason`: a skip added to a test file, `|| true` added to a test or validation
    file, or assertions removed from a test file net of the ones added to it. Assertions may go when the commit deletes more non-blank code
    outside the tests than it adds there, since that is the code they covered. A one-line edit nets to zero, so it covers nothing.
    `excused` holds the assertion lines of the declared tests the commit deletes whole. Only those the diff removes are left out of the count, and an
    added assertion with the text of one is that line moved, so it makes up for no other removal.
    `before` and `after` hold the sources of the Python test files the commit deletes or edits, as they were and as the edited ones are now, and
    `added` those of the new ones the test runner collects. A removed statement that appears whole in a new one, or added to an edited one, has moved: each new statement
    covers one removal and offsets nothing else. `modules` names the base's modules and the ones the commit creates, and a statement
    still matches when only such a base name became such a new one. `followed` holds the (file, line) of each added skip that
    only follows a removed re-export, names repeated skips once or moved with its file, and `guarded` that of each line whose every `|| true` ends a guard in a
    stop function. Neither is counted."""
    found, lost, excused = [], {}, excused or {}
    moved = Counter(text.strip() for path, _, sign, text, was in rows if sign == "-" and ASSERT.search(text) and was in excused.get(path, ()))
    code = [sign for path, _, sign, text, _ in rows if not TEST_FILE.search(path) and text.strip()]
    net_code = code.count("-") - code.count("+")
    counted = set()  # (sign, path, line) of the assertion lines left out of the count; a removed line goes by its number before the commit
    for path, line, sign, text, _ in rows:
        if sign == "+" and TEST_FILE.search(path) and ASSERT.search(text) and moved[text.strip()]:
            moved[text.strip()] -= 1
            counted.add(("+", path, line))
    new = [(path, key, numbers) for path, key, numbers in _asserting(added or {})
           if not any(("+", path, n) in counted for n in numbers)]  # the copy of a declared removal covers nothing else
    put = {(path, line) for path, line, sign, _, _ in rows if sign == "+"}  # a statement of an edited test file whose assertion lines the diff adds is a copy too (#1951)
    new += [(path, key, numbers) for path, key, numbers in _asserting(after or {})
            if all((path, n) in put and ("+", path, n) not in counted for n in numbers)]
    held = _asserting(before or {})
    # a statement has left its file when the file holds it fewer times than before and the diff removes its assertion lines
    spare = Counter((path, key) for path, key, _ in held) - Counter((path, key) for path, key, _ in _asserting(after or {}))
    dropped = {(path, was) for path, _, sign, _, was in rows if sign == "-"}
    removals = []
    for path, key, numbers in held:
        if spare[path, key] and all((path, n) in dropped and n not in excused.get(path, ()) for n in numbers):
            spare[path, key] -= 1
            removals.append((path, key, numbers))
    # a copy goes only to a file still net down, so a statement edited in place takes none, and first to the file that gained the fewest
    # assertions, a deleted one gaining none. shortcut: greedy, so two files that both gain some can contend for a copy; match them when one is refused
    tally = Counter((path, sign) for path, line, sign, text, was in rows if ASSERT.search(text)
                    and (was not in excused.get(path, ()) if sign == "-" else ("+", path, line) not in counted))
    short = Counter({path: tally[path, "-"] - tally[path, "+"] for path, _ in tally})
    removals.sort(key=lambda removal: tally[removal[0], "+"])
    for was, made in ((set(), set()), modules):  # equal copies first, so a renamed match takes none of them
        left = []
        for path, key, numbers in removals:
            hit = next((i for i, (_, other, _) in enumerate(new) if short[path] > 0 and _renamed(key, other, was, made)), None)
            if hit is None:
                left.append((path, key, numbers))
                continue
            to, _, came = new.pop(hit)
            short[path] -= len(numbers)
            counted.update([("-", path, n) for n in numbers] + [("+", to, n) for n in came])
        removals = left
    unmatched = {}
    for path, key, _ in removals if added else []:
        unmatched.setdefault(path, []).append(" ".join(key[0].split())[:120])
    for path, line, sign, text, was in rows:
        test = TEST_FILE.search(path)
        if sign == "+" and test and SKIP.search(text) and (path, line) not in followed:
            found.append(f"{path}:{line} adds a skip")
        if sign == "+" and (test or VALIDATION_FILE.search(path)) and OR_TRUE.search(text) and (path, line) not in guarded:
            found.append(f"{path}:{line} adds || true to a test command")
        if test and ASSERT.search(text) and not (sign == "-" and was in excused.get(path, ())) \
                and (sign, path, was if sign == "-" else line) not in counted:
            first, net, olds = lost.get(path, (None, 0, []))
            if sign == "-" and first is None:
                first = line
            lost[path] = (first, net + (1 if sign == "-" else -1), olds + [was] * (sign == "-"))
    if net_code <= 0:
        found += [f"{path}:{first} removes {net} assertion(s) without removing the code they cover"
                  + (f", unmatched in the new test files: {' | '.join(unmatched[path])}" if path in unmatched else "")
                  + _entries(path, olds, before, after, area)
                  for path, (first, net, olds) in lost.items() if net > 0]
    return found


def weakening(wt: Path, since: str, body: str) -> tuple[str, list[str]]:
    """(the refusal of the commit since `since` for a weakened test, or "", the tests the story names that it deletes whole). The drain's loop asks it
    of the merge base before the reader, and land asks it of the base it rebased on."""
    area, declared = intake.files_area(body), intake.removed_tests(body)
    # a Removes tests entry excuses a test only in a file the Files area lists by name, and a test file listed nowhere there refuses the commit (#1484)
    cuts = intake.removed_assertions(body)
    unlisted = [p for p in dict.fromkeys(entry.partition("::")[0] for entry in declared) if p not in area]
    gone, excused = _removed_whole(wt, since, declared)
    found = [f"{p} is on the Removes tests line and the Files area does not list it" for p in unlisted]
    found += [f"{p} is on the Removes assertions line and the Files area does not list it"
              for p in dict.fromkeys(entry.partition("::")[0] for entry in cuts) if p not in area]
    changed = [line.split("\t", 1) for line in gitfiles.run(wt, "diff", "--no-renames", "--name-status", since, "HEAD").stdout.splitlines()]
    added = {p: gitfiles.run(wt, "show", f"HEAD:{p}").stdout for s, p in changed if s == "A" and COLLECTED.search(p)}
    left = [(s, p) for s, p in changed if s != "A" and p.endswith(".py") and TEST_FILE.search(p)]
    before = {p: gitfiles.run(wt, "show", f"{since}:{p}").stdout for _, p in left}
    after = {p: gitfiles.run(wt, "show", f"HEAD:{p}").stdout for s, p in left if s != "D"}
    # shortcut: a module goes by its file's name, so a new package's folder name is none; upgrade when a move into a package is refused
    modules = tuple({Path(p).stem for p in paths if p.endswith(".py")}
                    for paths in (gitfiles.run(wt, "ls-tree", "-r", "--name-only", since).stdout.splitlines(), [p for s, p in changed if s == "A"]))
    rows = _changed_lines(gitfiles.run(wt, "diff", "--no-renames", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", "-U0", since, "HEAD").stdout)
    for path, numbers in _cut_assertions(wt, since, [c for c in cuts if c.partition("::")[0] in area], rows).items():
        excused.setdefault(path, set()).update(numbers)
    guarded, unguarded = _guards(wt, since, rows, changed)
    followed = _followed_skips(wt, since, rows) | _shared_skips(wt, since, rows, changed) | _moved_skips(rows, changed)
    found += unguarded + weakened(rows, excused, before, added, after, modules, followed, guarded, area)
    return f"Refused: this commit weakens a test, so nothing landed: {'; '.join(found)}." if found else "", gone


CUT_LINE = re.compile(r"^\W*Deletes:[ \t]*(?!(?:none|nothing)\b)\S", re.I | re.M)
SMALL_GROWTH = 25  # net lines the drain declares for a story itself


def _sized_body(wt: Path, since: str, body: str) -> str:
    """`body`, with an `Adds:` line a commit since `since` holds appended when the story names
    none: a multi-round build the drain has not copied it from still declares its growth, on
    any round's commit, so it is not refused for it again."""
    if limits.ADDS.search(body or "") or not since:
        return body
    own = limits.ADDS.search(gitfiles.out(wt, "log", f"{since}..HEAD", "--format=%B"))
    return f"{body or ''}\n{own[0].strip()}" if own else body


def small_growth(wt: Path, branch: str, body: str) -> int:
    """The net lines since origin/`branch`, the branch the story lands on, when the size gate
    refuses them and they pass the story's Adds line, or HEAD's own, or neither, by SMALL_GROWTH
    or fewer. Else 0, as for a story with a Deletes line, or with no Adds line anywhere under
    `noGrowth`."""
    since = gitfiles.out(wt, "merge-base", f"origin/{branch}", "HEAD").strip()
    body = _sized_body(wt, since, body)
    declared = limits.ADDS.search(body)
    unpaid = not declared and limits.read_limits(wt).get("noGrowth")
    if CUT_LINE.search(body) or unpaid or not since or not limits.size_refusal(wt, since, body):
        return 0
    net = limits.net_lines(wt, since)
    over = net - (int(declared[1].replace(",", "")) if declared else 0)
    return net if over <= SMALL_GROWTH else 0


def growth(wt: Path, since: str, branch: str, body: str) -> str:
    """The refusal of a story whose commits grow the files its Deletes line names, or the code past
    the size it declares, or "". A build may pass a small overage on the promise the drain declares
    it after, so land excuses the same `small_growth` leftover here, the one place both ask; a
    Deletes line's growth is never excused, since small_growth returns 0 for one."""
    if small_growth(wt, branch, body):
        return ""
    cut = CUT_LINE.search(body or "")
    size = limits.size_refusal(wt, since, _sized_body(wt, since, body))
    if not cut:
        return size
    named = body[cut.start():].split("\n", 1)[0]
    diff = gitfiles.run(wt, "diff", "--no-renames", "--numstat", since, "HEAD").stdout
    rows = [line.split("\t") for line in diff.splitlines()]
    rows = [(int(a), int(d), p) for a, d, p in rows if a.isdigit() and d.isdigit() and p in named]
    net = sum(a - d for a, d, _ in rows)
    if net <= 0:
        return size
    grew = ", ".join(f"{p} (+{a - d})" for a, d, p in rows if a > d)
    return (f"Refused: this story declares a Deletes line and adds {net} net line(s), so nothing "
            f"landed. Files that grew: {grew}.")
