#!/usr/bin/env python3
"""Voice violations in one repo's markdown, as the audit's lean-fleet pass.

Usage:
    fleet_check.py [repo]   # the voice scan of every tracked markdown file

Output is the `== Voice` heading, each voice finding as `file:line: kind`, then the `voice:` status line, or `voice: skipped` when no
voice file is configured. A repo archived on GitHub prints the one skip line `repo_state.skip_line` gives instead and exits 0.
Exit status is 1 when anything is flagged. It edits nothing.
Tests: python3 -m unittest test_fleet_check   (from this scripts/ folder)
"""

import argparse
import re
import sys
from pathlib import Path

from _fleet import read, tracked
try:
    from lib import repo_state
    from lib.local_config import OC_ROOT, voice_file
except ImportError:  # a copied skill has no lib: it asks only for ~/.claude/VOICE.md and checks no archive
    OC_ROOT = voice_file = repo_state = None

CONTRAST = re.compile(
    r"\b(?:not\b[^.\n]{1,60}?,?\s*\bbut\b|rather than\b|instead of\b|less\b[^.\n]{1,40}?,\s*more\b|it is not about\b)"
    r"|,\s+not\s+(?:a|an|the|by|at|in|on|to|for|from|this|that|its|their|my|our|your)\b"
    r"|\band\s+not\s+(?:a|an|the|by|at|in|on|to|for|from|with)\b", re.I)
QUOTED = re.compile(r'"[^"\n]*"')
SMALL = {"a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with", "vs", "is", "at", "by"}
CURLY = "‘’“”"


def title_case(text):
    words = re.findall(r"[A-Za-z][A-Za-z'-]*", text)
    major = [w for w in words[1:] if w.lower() not in SMALL and not w.isupper()]
    return len(major) >= 2 and all(w[0].isupper() for w in major)


def names_the_repo(text, repo, stripped):
    """A top-level title that spells the repo's own name is a proper noun, so Title Case is its name."""
    squash = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())
    return stripped.startswith("# ") and squash(text) == squash(Path(repo).resolve().name)


def voice_configured(repo):
    """True when the repo ships docs/VOICE.md, or the user has a voice file: the owner's own (OLIVERCODE_VOICE_FILE or `voiceFile`), or ~/.claude/VOICE.md."""
    if (Path(repo) / "docs" / "VOICE.md").is_file():
        return True
    if voice_file and voice_file() != OC_ROOT / "docs" / "VOICE.md":  # voice_file falls back to the shipped file when the owner's file is missing
        return True
    return (Path.home() / ".claude" / "VOICE.md").is_file()


def voice_findings(repo, files):
    """(file, line, kind) for each violation in a tracked markdown file, skipping fenced code.
    Python files are not scanned: their comments and test names are not text a person reads."""
    found = []
    for rel in files:
        if not rel.endswith(".md"):
            continue
        fenced = False
        for n, line in enumerate(read(repo, rel).splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("```"):
                fenced = not fenced
                continue
            if fenced:
                continue
            heading = re.match(r"#{1,6}\s+(.*)", stripped)
            if CONTRAST.search(QUOTED.sub('', line)):
                found.append((rel, n, "contrast framing"))
            if re.match(r"[-*]\s+.*\.$", stripped) and not stripped.endswith(("...", "etc.")):
                found.append((rel, n, "trailing period on a bullet"))
            if any(c in line for c in CURLY):
                found.append((rel, n, "curly quotes"))
            if heading and title_case(heading.group(1)) and not names_the_repo(heading.group(1), repo, stripped):
                found.append((rel, n, "Title Case heading"))
    return found


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", nargs="?", default=".")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    state = repo_state.archived(repo) if repo_state else None
    if state:
        print(repo_state.skip_line(repo.name, state))
        return 0
    files = tracked(repo)

    print("== Voice")
    configured = voice_configured(repo)
    findings = voice_findings(repo, files) if configured else []
    kinds = {}
    for rel, n, kind in findings:
        print(f"{rel}:{n}: {kind}")
        kinds[kind] = kinds.get(kind, 0) + 1
    if not configured:
        print("voice: skipped, no voice file is configured")
    elif kinds:
        print("voice: " + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items())))
    else:
        print("voice: no violations found")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
