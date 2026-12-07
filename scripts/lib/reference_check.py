"""Backtick repo-path reference integrity.

The markdown-link half only sees inline `[text](path.md)` links.
This repo's real cross-references are backtick-quoted repo paths, and there are two
orders of magnitude more of them. A link checker that only reads markdown link
syntax cannot see a stale path in a backtick.

A "reference" here is a backtick-quoted token whose first path segment is a tracked
top-level directory. A JSON config's string values name paths and skills the same way, so a
config that names a missing file or skill fails too. Anything else (prose, commands, identifiers) is ignored.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from lib.gitfiles import tracked_files
from lib.repo_gates import HOOK_FILES

BACKTICK = re.compile(r"`([^`\n]+)`")

# A token is a repo path when it starts with one of these.
TRACKED_ROOTS = (
    "scripts/",
    "core/",
    "docs/",
    "shared/",
    "skills/",
    "tests/",
    ".githooks/",
    ".github/",
    ".claude-optimization/",
)

# `$OC/` names a path inside this repo from any directory.
OC_PREFIX = "$OC/"

# A JSON string under these keys names a skill, checked as skills/<name>/SKILL.md.
SKILL_KEYS = frozenset({"skill", "skills"})

# A JSON value under these keys names a path in a downstream repo.
DOWNSTREAM_KEYS = frozenset({"target"})

PLACEHOLDER_CHARS = set("<>*|$")

# Paths correct as written that resolve in a downstream repo.
DOWNSTREAM_RELATIVE = frozenset(
    {
        "docs/repo-structure-contract.md",
        ".githooks/pre-commit-private",
    }
)

# Built hooks git ignores (HOOK-OUTPUTS-1), absent in a fresh clone.
BUILT_HOOKS = frozenset(
    [f"core/templates/project/{name}" for name in HOOK_FILES]
    + [f".githooks/{name}" for name in ("pre-commit", "pre-push", "commit-msg")]
)

# Describes the repo a template is stamped into.
TEMPLATE_PREFIX = "core/templates/"

# A plan names paths that do not exist yet or live in another repo.
PLANS_PREFIX = "docs/plans/"

# The audit's findings ledger records each location as it stood on the audit's date.
FINDINGS_LEDGER = "docs/AUDIT-FINDINGS.json"

# A skill test names paths inside its own fixture.
SKILL_TEST = re.compile(r"^skills/[^/]+/scripts/test_[^/]+\.py$")

# Gitignored local layers, absent in a fresh clone.
OPTIONAL_PREFIXES = (
    ".claude-optimization/memory/",
    ".claude-optimization/state/",
    "docs/backlog-config.local.json",
)


def _tracked_files(repo_root: Path) -> list[str]:
    """Tracked files plus untracked-but-not-ignored ones, so a brand-new file is seen before its commit."""
    return sorted(set(tracked_files(repo_root, "--cached", "--others", "--exclude-standard")))


def _is_path(token: str) -> bool:
    return token.startswith(TRACKED_ROOTS)


def _is_exempt(token: str) -> bool:
    return any(c in token for c in PLACEHOLDER_CHARS) or token in DOWNSTREAM_RELATIVE or token in BUILT_HOOKS or token.startswith(OPTIONAL_PREFIXES)


def _candidates(text: str) -> list[tuple[int, str]]:
    """(line, token) for each backtick repo path in the text."""
    found = []
    for match in BACKTICK.finditer(text):
        raw = match.group(1)
        token = raw.strip().split()[0] if raw.strip() else ""
        token = token.rstrip(".,;:)").split("(")[0]
        if token.startswith(OC_PREFIX):
            token = token[len(OC_PREFIX):]
        if _is_path(token):
            found.append((text.count("\n", 0, match.start()) + 1, token))
    return found


def _json_strings(node, skill: bool = False):
    """(text, names_skill) for every string in a parsed JSON config, keys included (a key can name a file too)."""
    if isinstance(node, str):
        yield node, skill
    elif isinstance(node, list):
        for item in node:
            yield from _json_strings(item, skill)
    elif isinstance(node, dict):
        for key, value in node.items():
            yield key, False
            if key not in DOWNSTREAM_KEYS:
                yield from _json_strings(value, key in SKILL_KEYS)


def _json_candidates(text: str) -> list[tuple[int, str, bool]]:
    """(line, token, names_skill) for each JSON string that is a repo path or names a skill. Unparseable JSON names nothing."""
    try:
        strings = list(_json_strings(json.loads(text)))
    except ValueError:
        return []
    lines = text.splitlines()
    found = []
    for token, skill in strings:
        if not (_is_path(token) or skill):
            continue
        needle = json.dumps(token, ensure_ascii=False)
        line = next((n for n, value in enumerate(lines, 1) if needle in value), 1)
        found.append((line, token, skill and not _is_path(token)))
    return found


def check_references(repo_root: Path) -> tuple[int, list[str]]:
    """Return (checked_count, [failure lines]).

    A reference fails when it names a path under a tracked root that does not exist
    on disk and is not exempt. Directory references (trailing slash) are checked as
    directories; everything else must be a file or a directory.
    """
    failures: list[str] = []
    checked = 0

    for rel in _tracked_files(repo_root):
        if rel.startswith(TEMPLATE_PREFIX) or rel.startswith(PLANS_PREFIX) or rel == FINDINGS_LEDGER or SKILL_TEST.match(rel):
            continue
        if not rel.endswith((".md", ".json", ".sh", ".py", ".yml", ".yaml", ".mjs")):
            continue
        path = repo_root / rel
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        refs = [(line, token, False) for line, token in _candidates(text)]
        if rel.endswith(".json"):
            refs += _json_candidates(text)
        for line, token, skill in refs:
            if _is_exempt(token):
                continue
            checked += 1
            if skill:
                target = repo_root / "skills" / token / "SKILL.md"
                if not target.is_file():
                    failures.append(f"  [BROKEN REF] {rel}:{line} -> `{token}` (no skills/{token}/SKILL.md)")
                continue
            # pathlib drops a trailing slash, so `exists()` alone let a file pass as a directory.
            target = repo_root / token
            if not (target.is_dir() if token.endswith("/") else target.exists()):
                failures.append(f"  [BROKEN REF] {rel}:{line} -> `{token}` (not found on disk)")

    return checked, failures


# The file part of a markdown link, with any #anchor after it, so x.md#part is checked as x.md.
MD_LINK = re.compile(r"\]\(([^)#\s]*\.md)(?:#[^)]*)?\)")
LINK_ROOTS = ("docs/", "core/", "shared/", "skills/", "README.md", "CLAUDE.md")  # every tracked home of plain [text](path.md) links


def check_markdown_links(repo_root: Path) -> tuple[int, list[str]]:
    """(links checked, [failure lines]) for inline markdown links ending in .md, resolved relative to the file that holds them. External and
    anchor-only links pass. Files come from _tracked_files, so an ignored .md is not read (#1885)."""
    root, checked, failures = Path(repo_root), 0, []
    for rel in _tracked_files(root):
        if not rel.endswith(".md") or not rel.startswith(LINK_ROOTS):
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:  # a tracked file deleted from the worktree
            continue
        for link in MD_LINK.findall(text):
            if link.startswith(("http://", "https://", "#")):
                continue
            target = os.path.normpath((root / rel).parent / link)  # normpath works when an intermediate folder is missing
            checked += 1
            if not os.path.isfile(target):
                failures.append(f"  [BROKEN] {rel} → {link} (resolved to {target}, not found)")
    return checked, failures


def report(repo_root: Path, quiet: bool = False) -> int:
    """Run both passes, print the summary, and return its exit code."""
    say = (lambda *_: None) if quiet else print
    say("=== Internal Link Integrity Check ===\n")
    checked, failures = check_markdown_links(repo_root)
    ref_checked, ref_failures = check_references(repo_root)
    for line in failures + ref_failures:
        print(line)
    broken = len(failures) + len(ref_failures)
    say("\n--- Summary ---")
    say(f"  Markdown links checked:   {checked}")
    say(f"  Repo path refs checked:   {ref_checked}")
    say(f"  Broken: {broken}")
    if broken:
        print(f"\nFAIL: {broken} broken internal reference(s) found")
        return 1
    say("\nOK: all internal references valid")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(report(Path(__file__).resolve().parents[2], "--quiet" in sys.argv[1:]))
