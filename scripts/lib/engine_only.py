"""An OliverCode clone is engine only: personal files are refused at commit and failed by validation.

A personal file is one that belongs to a single owner: this machine's config,
local memory, a story or queue item, or any file whose path or text names another of the owner's repos. All of
those live in a private repo. The commit gate runs this module through docs/SUITE-CHECKS.json
on the staged files, and on the whole checkout.
"""

from __future__ import annotations

import fnmatch
import subprocess
import sys
from pathlib import Path

from lib.fleet_name_check import fleet_names, name_pattern

# Paths that only ever hold one owner's data.
PERSONAL_GLOBS = (
    "olivercode.local.json", "*.local.json", "docs/LESSONS.jsonl", ".claude-optimization/memory/*",
    ".claude-optimization/state/*", "stories/*", "docs/stories/*", "queue/*", "owner-queue/*", "docs/owner-queue/*",
)
# Owners the tree's own sample data uses, so a private repo named like a sample repo (acme/widgets) never blocks it.
SAMPLE_OWNERS = frozenset({"o", "acme", "me", "example", "you", "someone"})
FIX = "move it to the private fleet repo and keep it out of this checkout"


def _read(root: Path, rel: str) -> str:
    done = subprocess.run(["git", "-C", str(root), "show", f":{rel}"], capture_output=True, text=True, errors="replace", check=False)
    return done.stdout if done.returncode == 0 else ""


def _names_fleet(pattern, text: str) -> bool:
    """True when TEXT holds an owner/name match whose owner is not a sample owner."""
    return any(m.group(0).rstrip("/").split("/")[-2].lower() not in SAMPLE_OWNERS for m in pattern.finditer(text))


def personal_findings(root: Path, paths: list[str]) -> list[str]:
    """One line per personal file among PATHS: the file, why it is personal and the fix."""
    names = fleet_names()
    pattern = name_pattern(names) if names else None
    found = []
    for rel in paths:
        if rel.startswith(".secrets/") and rel != ".secrets/README.md":
            found.append(f"{rel} is a secret: unstage it and keep it out of git")
            continue
        if any(fnmatch.fnmatch(rel, g) for g in PERSONAL_GLOBS) and not rel.endswith(".example.json"):
            why = "is personal to one owner"
        elif pattern and (_names_fleet(pattern, rel) or _names_fleet(pattern, _read(root, rel))):
            why = "names a fleet repo"
        else:
            continue
        found.append(f"{rel} {why}: {FIX}")
    return found


def main(argv: list[str]) -> int:
    """The commit gate: refuse the staged files named in ARGV that are personal."""
    root = Path.cwd()
    found = personal_findings(root, argv)
    for line in found:
        print(f"BLOCKED: {line}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
