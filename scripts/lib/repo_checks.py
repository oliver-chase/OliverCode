#!/usr/bin/env python3
"""The bloat check and the code quality check of validate.sh, each one pass over one `git ls-files` listing (#757).

    repo_checks.py bloat DIR      # archive-style directories, files that mark themselves historical, a docs-to-code ratio warning
    repo_checks.py quality DIR    # TS files, Python errors, hardcoded main, unimported modules
    repo_checks.py style DIR      # the pre-commit gate: added lines past docs/LIMITS.json
    repo_checks.py legacy DIR     # code that still serves a replaced version, with the #story that replaced it (#1949); run by hand, not a gate

Each exits 1 on a failure. The checks run in-process, so a repo of hundreds of files costs one git call and one Python start.
"""

from __future__ import annotations

import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run as a script, scripts/lib is on the path, not scripts/
from lib import gitfiles  # noqa: E402

RATIO_MAX = 0.60
ARCHIVE = re.compile(r"(^|/)(archive|archived|old|legacy)/", re.I)
HISTORICAL = re.compile(r"^\**\s*(status:\s*)?(HISTORICAL|DEPRECATED|SUPERSEDED|ARCHIVED)\b", re.I)
TEXT_SUFFIXES = frozenset({".md", ".py", ".ts", ".tsx", ".js", ".mjs", ".sh", ".json", ".yml", ".yaml", ".txt", ".plist"})
CODE_SUFFIXES = (".py", ".sh", ".js", ".mjs", ".ts", ".tsx")
# One label per kind of replaced version; a line is listed once, under the first label that matches.
LEGACY_MARKERS = (
    ("old format", re.compile(r"\blegacy\b|\b(older|old|previous|pre-v\d+)\s+(format|schema|layout|record|entry|entries|file|config|version)s?\b", re.I)),
    ("removed command", re.compile(r"\b(command|subcommand|flag|option)s?\b.{0,40}\b(removed|retired)\b|\b(removed|retired)\b.{0,40}\b(command|subcommand|flag|option)s?\b", re.I)),
    ("deprecated name", re.compile(r"\bdeprecat\w*|\balias(es)? for\b", re.I)),
    ("fallback", re.compile(r"\bfall ?back\b.{0,60}\b(older|old|legacy|without|missing|absent)\b", re.I)),
    ("previous behavior", re.compile(r"\bbackward[- ]compat\w*|\bkept for\b|\bfor compat\w*|\b(old|previous) behaviou?r\b", re.I)),
)
REPLACED_BY = re.compile(r"#\d+")  # a story or commit number the line cites as its replacement


def tracked(dir_: str, *patterns: str) -> list[str] | None:
    """The tracked files (optionally matching pathspecs), or None when dir_ is not a git repository."""
    if subprocess.run(["git", "-C", dir_, "rev-parse", "--show-toplevel"], capture_output=True).returncode != 0:
        return None
    return gitfiles.tracked_files(Path(dir_), *(["--", *patterns] if patterns else []))


def _lines(path: Path) -> int:
    """What `wc -l` reports: the newline count. A missing file counts 0."""
    try:
        return path.read_bytes().count(b"\n")
    except OSError:
        return 0


def bloat(dir_: str) -> int:
    print("=== validate: checking for bloat and legacy files ===")
    files = tracked(dir_)
    if files is None:
        print(f"  [SKIP] {dir_} is not a git repository")
        return 0
    archive, marked, doc_loc, total_loc = [], [], 0, 0
    for f in files:
        path = Path(dir_) / f
        n = _lines(path) if Path(f).suffix in TEXT_SUFFIXES and path.is_file() else 0  # a binary's 0x0a bytes are not lines
        total_loc += n
        if ARCHIVE.search(f):
            archive.append(f)
        if f.endswith(".md"):
            doc_loc += n
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    head = [next(fh, "") for _ in range(5)]
            except OSError:
                head = []
            if any(HISTORICAL.search(line) for line in head):
                marked.append(f)
    hits = 0
    if archive:
        print("  [FAIL] tracked files under archive-style directories (delete them, git history is the archive):" + "".join(f"\n  - {f}" for f in archive))
        hits = 1
    if marked:
        print("  [FAIL] files that mark themselves historical or deprecated (delete or update them):" + "".join(f"\n  - {f}" for f in marked))
        hits = 1
    if total_loc > 0:
        ratio = doc_loc / total_loc
        if ratio > RATIO_MAX:
            print(f"  [WARN] docs are {ratio:.2f} of the repo's lines ({doc_loc} of {total_loc}; threshold {RATIO_MAX:.2f}) - run the audit skill on the docs")
    if hits:
        print("=== validate: bloat check FAILED ===")
        return 1
    print("=== validate: bloat check passed ===")
    return 0


def _syntax_error(path: Path) -> bool:
    try:
        ast.parse(path.read_text(encoding="utf-8"))
    except Exception:  # a syntax error, a null byte, a bad encoding or a missing file all fail the file
        return True
    return False


def quality(dir_: str) -> int:
    print("=== validate: checking code quality ===")
    files = tracked(dir_, "*.ts", "*.tsx", "*.py")
    if files is None:
        print(f"  [SKIP] {dir_} is not a git repository")
        return 0
    from lib import limits, quality_checks
    issues, most = 0, limits.read_limits(Path(dir_)).get("fileLines", 400)
    for rel in files:
        if not rel.endswith((".ts", ".tsx")) or re.search(r"\.test\.", rel):
            continue
        n = _lines(Path(dir_) / rel)
        if n > most:
            print(f"  [FAIL] {dir_}/{rel} has {n} lines (limit {most})")
            issues += 1
    for rel in files:
        if rel.endswith(".py") and _syntax_error(Path(dir_) / rel):
            print(f"  [FAIL] syntax error in {dir_}/{rel}")
            issues += 1
    for where in quality_checks.hardcoded_main(dir_, files):
        print(f"  [FAIL] {where} reads git for main; use agent_loop.default_branch")
        issues += 1
    lib, tests = Path(dir_) / "scripts" / "lib", Path(dir_) / "tests"
    if lib.is_dir() and tests.is_dir():
        imported: set[str] = set()  # module names a test imports, as lib.X, from lib or load_script
        for test in sorted(tests.glob("*.py")):
            if _syntax_error(test):
                continue  # the syntax check above names it
            for node in ast.walk(ast.parse(test.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    imported.update(a.name.rsplit(".", 1)[-1] for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    last = node.module.rsplit(".", 1)[-1]
                    imported.update([a.name for a in node.names] if last == "lib" else [last])
                elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "load_script":
                    imported.update(Path(a.value).stem for a in node.args[:1]
                                    if isinstance(a, ast.Constant))
        for module in sorted(lib.glob("*.py")):
            if module.stem != "__init__" and module.stem not in imported:
                print(f"  [FAIL] no test file imports scripts/lib/{module.stem}.py")
                issues += 1
    if issues:
        print(f"=== validate: code quality FAILED ({issues} issue(s)) ===")
        return 1
    print("=== validate: code quality passed ===")
    return 0

STYLE_SUFFIXES = (".py", ".sh", ".ts", ".tsx")
STORY_REF = re.compile(r"#\d+")
HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")
BRACED_FUNCTION = re.compile(
    r"^(\s*)(?:(?:export\s+)?(?:async\s+)?function\s+(\w+)|(\w+)\s*\(\)\s*\{)")
COMMENT_MARK = {".sh": re.compile(r"(?:^|\s)#(?!!).*"), ".ts": re.compile(r"//.*|^\s*(?:/\*|\*).*")}
# shortcut: no escaped quotes or multi-line strings; upgrade if a style row misses a real
# comment because of one
QUOTED_SPAN = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"|`[^`\n]*`")


def _added_lines(root: str) -> dict[str, set[int]]:
    """The line numbers each staged code file adds, read from the staged diff.
    During a merge a line counts only when the staged tree also adds it against
    MERGE_HEAD, so a line the other parent brings is not the merge's own."""
    added = _diff_added(root)
    if gitfiles.out(Path(root), "rev-parse", "-q", "--verify", "MERGE_HEAD").strip():
        other = _diff_added(root, "MERGE_HEAD")
        added = {rel: lines & other.get(rel, set()) for rel, lines in added.items()}
    return added


def _diff_added(root: str, base: str | None = None) -> dict[str, set[int]]:
    """The line numbers each staged code file adds against base.

    base None means HEAD, and an unborn HEAD counts as empty."""
    diff = gitfiles.out(
        Path(root), "-c", "core.quotepath=false", "diff", "--cached", "-U0", "--no-renames",
        "--diff-filter=ACMT", *([base] if base else []), "--", *(f"*{s}" for s in STYLE_SUFFIXES))
    added: dict[str, set[int]] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            current = added.setdefault(line[6:], set())
        elif current is not None and (hunk := HUNK.match(line)):
            start, count = int(hunk.group(1)), int(hunk.group(2) or 1)
            current.update(range(start, start + count))
    return added


def _py_spans(text: str) -> tuple[list[tuple[int, str]], list[tuple[int, int, str]]]:
    """(line, text) of each comment and docstring line, and (first, last, name) of each function."""
    try:
        tree = ast.parse(text)
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        comments = [(t.start[0], t.string) for t in tokens if t.type == tokenize.COMMENT]
    except (SyntaxError, tokenize.TokenError):
        return [], []
    lines, functions = text.splitlines(), []
    for node in ast.walk(tree):
        is_function = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if is_function:
            functions.append((node.lineno, node.end_lineno, node.name))
        has_doc = is_function or isinstance(node, (ast.Module, ast.ClassDef))
        if has_doc and ast.get_docstring(node):
            doc = node.body[0]
            comments += [(n, lines[n - 1]) for n in range(doc.lineno, doc.end_lineno + 1)]
    return comments, functions


def _braced_spans(text: str, rel: str) -> tuple[list[tuple[int, str]], list[tuple[int, int, str]]]:
    """The same for a shell or TypeScript file.

    shortcut: a function ends at the first closing brace at its own indent, so upgrade
    when a code style misses one."""
    lines, comments, functions = text.splitlines(), [], []
    marker = COMMENT_MARK[".sh" if rel.endswith(".sh") else ".ts"]
    for n, line in enumerate(lines, 1):
        unquoted = QUOTED_SPAN.sub(lambda m: "_" * len(m.group()), line)  # a space would open a #
        if found := marker.search(unquoted):
            comments.append((n, line[found.start():found.end()]))
        if head := BRACED_FUNCTION.match(line):
            close = f"{head.group(1)}}}"
            end = next((m for m in range(n + 1, len(lines) + 1) if lines[m - 1] == close), n)
            functions.append((n, end, head.group(2) or head.group(3)))
    return comments, functions


def _style_rows(rel: str, text: str, added: set[int], width: int,
                length: int) -> tuple[list[str], list[tuple[str, int, str, int]]]:
    """(rows that block for a wide line or a story-naming comment, (file, first line, name, length)
    of each function over functionLines that an added line touches)."""
    spans = _py_spans if rel.endswith(".py") else lambda t: _braced_spans(t, rel)
    comments, functions = spans(text)
    rows = [f"{rel}:{n} line is {len(line)} wide (lineWidth {width} in docs/LIMITS.json)"
            for n, line in enumerate(text.splitlines(), 1) if n in added and len(line) > width]
    rows += [f"{rel}:{n} comment names a story ({STORY_REF.search(c).group()}), "
             "and code comments hold no story numbers"
             for n, c in comments if n in added and STORY_REF.search(c)]
    long_funcs = [(rel, first, name, last - first + 1) for first, last, name in functions
                  if last - first + 1 > length and any(first <= n <= last for n in added)]
    return rows, long_funcs


def staged_style(root: str) -> int:
    """Block a commit whose added lines name a story, run wide, or end a function past twice
    functionLines that nothing declares. Note one merely past functionLines."""
    try:
        cfg = json.loads((Path(root) / "docs" / "LIMITS.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    width, length = cfg.get("lineWidth", 100), cfg.get("functionLines", 40)
    cap, blocked, long_funcs = length * 2, [], []
    for rel, added in _added_lines(root).items():
        text = gitfiles.out(Path(root), "show", f":{rel}")
        rows, funcs = _style_rows(rel, text, added, width, length)
        blocked += rows
        long_funcs += funcs
    declared = {}  # {function name: the lines it may run to}
    if any(n > cap for *_, n in long_funcs):
        from lib import cmd_land, limits  # noqa: PLC0415 -- only a function past the cap needs them
        recorded = limits.read_limits(Path(root)).get("longFunctions", {})
        declared = {name: row["lines"] for name, row in recorded.items()}
        # a story that cannot be read declares nothing, so its long function still blocks
        branch = gitfiles.out(Path(root), "branch", "--show-current").strip()
        story = re.fullmatch(r"story/(\d+)", branch)
        body = cmd_land.story_body(Path(root), story[1]) if story else None
        declared.update((name, int(n.replace(",", "")))
                        for name, n, _ in limits.LONG_FUNCTION.findall(body or ""))
    for rel, first, name, n in long_funcs:
        where = f"{rel}:{first} function {name} is {n} lines"
        if n > max(cap, declared.get(name, 0)):
            blocked.append(f"{where} (functionLines {length} in docs/LIMITS.json, "
                           f"over the {cap}-line cap)")
        else:
            print(f"  NOTE: {where}, over functionLines {length} in docs/LIMITS.json: "
                  "one job done well is reviewed, not split for length alone.")
    for row in blocked:
        print(f"  BLOCKED: {row}")
    return 1 if blocked else 0


def legacy(dir_: str) -> int:
    """Read-only: list each code line that serves a replaced version, then the count. Exit 1 when any is listed."""
    print("=== legacy scan: code that serves a replaced version ===")
    files = tracked(dir_, *(f"*{s}" for s in CODE_SUFFIXES))
    if files is None:
        print(f"  [SKIP] {dir_} is not a git repository")
        return 0
    # The scan's own marker list and the tests that quote it are not code that serves a replaced version.
    files = [f for f in files if f != "scripts/lib/repo_checks.py" and not f.startswith("tests/")]
    found = []
    for rel in files:
        try:
            lines = (Path(dir_) / rel).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number, text in enumerate(lines, 1):
            label = next((name for name, pattern in LEGACY_MARKERS if pattern.search(text)), None)
            if label:
                ref = REPLACED_BY.search(text)
                found.append(f"  [LEGACY] {rel}:{number} ({label}) replaced by {ref.group() if ref else 'none cited'}: {text.strip()[:160]}")
    for line in found:
        print(line)
    print(f"=== legacy scan: {len(found)} place(s) ===")
    return 1 if found else 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] in ("bloat", "quality", "legacy", "style"):
        checks = {"bloat": bloat, "quality": quality, "legacy": legacy, "style": staged_style}
        return checks[argv[0]](argv[1])
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
