#!/usr/bin/env python3
"""The bloat check and the code quality check of validate.sh, each one pass over one `git ls-files` listing (#757).

    repo_checks.py bloat DIR      # archive-style directories, files that mark themselves historical, a docs-to-code ratio warning
    repo_checks.py quality DIR    # TypeScript files over 400 lines, Python syntax errors, scripts/lib modules no test mentions
    repo_checks.py legacy DIR     # code that still serves a replaced version, with the #story that replaced it (#1949); run by hand, not a gate

Each prints what validate.sh printed when it forked wc, head, grep and python3 once per file, and exit 1 on a failure. The
checks run in-process, so a repo of hundreds of files costs one git call and one Python start.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run as a script, scripts/lib is on the path, not scripts/
from lib import gitfiles  # noqa: E402

RATIO_MAX = 0.60
TS_LINE_LIMIT = 400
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
    issues = 0
    files = tracked(dir_, "*.ts", "*.tsx", "*.py") or []
    for rel in files:
        if not rel.endswith((".ts", ".tsx")) or re.search(r"\.test\.", rel):
            continue
        n = _lines(Path(dir_) / rel)
        if n > TS_LINE_LIMIT:
            print(f"  [FAIL] {dir_}/{rel} has {n} lines (limit {TS_LINE_LIMIT})")
            issues += 1
    for rel in files:
        if rel.endswith(".py") and _syntax_error(Path(dir_) / rel):
            print(f"  [FAIL] syntax error in {dir_}/{rel}")
            issues += 1
    lib, tests = Path(dir_) / "scripts" / "lib", Path(dir_) / "tests"
    if lib.is_dir() and tests.is_dir():
        corpus = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(tests.glob("*.py")))
        for module in sorted(lib.glob("*.py")):
            if module.stem == "__init__":
                continue
            if not re.search(rf"(^|[^A-Za-z0-9_]){re.escape(module.stem)}([^A-Za-z0-9_]|$)", corpus, re.M):
                print(f"  [FAIL] no test file mentions scripts/lib/{module.stem}.py")
                issues += 1
    if issues:
        print(f"=== validate: code quality FAILED ({issues} issue(s)) ===")
        return 1
    print("=== validate: code quality passed ===")
    return 0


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
    if len(argv) == 2 and argv[0] in ("bloat", "quality", "legacy"):
        return {"bloat": bloat, "quality": quality, "legacy": legacy}[argv[0]](argv[1])
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
