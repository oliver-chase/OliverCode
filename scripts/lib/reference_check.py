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

BACKTICK = re.compile(r"`([^`\n]+)`")

# First path segment must be one of these for a token to be treated as a repo path.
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

# `$OC/...` is how CLAUDE.md names a path inside this repo from any working directory, so it
# is a real reference once the prefix comes off. Any other `$` still marks a placeholder.
OC_PREFIX = "$OC/"

# A JSON string under one of these keys names a skill: a bare name is checked as skills/<name>/SKILL.md.
SKILL_KEYS = frozenset({"skill", "skills"})

# A JSON value under one of these keys names where a file lands in a downstream repo (the bootstrap manifest's
# `target`), so it is correct as written and absent here, like DOWNSTREAM_RELATIVE.
DOWNSTREAM_KEYS = frozenset({"target"})

# Placeholder syntax — the token names a shape, and no such file exists.
PLACEHOLDER_CHARS = set("<>*|$")

# Paths that are correct as written but resolve inside a downstream repo, outside this
# one. A contract that tells another repo where to put its files necessarily names
# paths absent here; flagging them would make the contract unwritable.
DOWNSTREAM_RELATIVE = frozenset(
    {
        "docs/repo-structure-contract.md",
        ".githooks/pre-commit-private",
    }
)

# Hooks that scripts/build-hooks.py builds and git ignores (HOOK-OUTPUTS-1), and OliverCode's own
# .githooks links to them. A fresh clone holds none of them until a command builds them.
BUILT_HOOKS = frozenset(
    [f"core/templates/project/{name}" for name in ("pre-commit", "pre-commit-private", "pre-push", "commit-msg")]
    + [f".githooks/{name}" for name in ("pre-commit", "pre-push", "commit-msg")]
)

# Everything under here describes the repo a template is stamped INTO.
TEMPLATE_PREFIX = "core/templates/"

# A plan's whole job is describing paths that don't exist yet (what Step N will build)
# or that exist in a different repo the plan is centered on (the vault, a fleet repo) --
# neither case is a real claim about this repo's current tree. A plan doc describing a
# not-yet-built path would otherwise fail like a real broken reference.
PLANS_PREFIX = "docs/plans/"

# A skill's own tests build fake skills in a temporary folder and name paths inside them,
# so their paths describe that fixture, never this repo's tree.
SKILL_TEST = re.compile(r"^skills/[^/]+/scripts/test_[^/]+\.py$")

# Gitignored local layers. Documenting them is correct, and a fresh clone lacks them --
# these must stay exempt or `validate.sh` fails for everyone who forks this repo
# (verified against a clean clone: memory/ and state/ are created per user, never tracked).
OPTIONAL_PREFIXES = (
    ".claude-optimization/memory/",
    ".claude-optimization/state/",
    "docs/backlog-config.local.json",
)


def _tracked_files(repo_root: Path) -> list[str]:
    """Tracked files PLUS untracked-but-not-ignored ones.

    `--others --exclude-standard` matters: a brand-new file is untracked until the
    commit that adds it, so a tracked-only listing cannot see broken references in
    the very change being made.
    """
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
        if rel.startswith(TEMPLATE_PREFIX) or rel.startswith(PLANS_PREFIX) or SKILL_TEST.match(rel):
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
