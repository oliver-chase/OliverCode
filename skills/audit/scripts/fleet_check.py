#!/usr/bin/env python3
"""Voice violations in one repo's markdown, as the audit's lean-fleet pass.

Usage:
    fleet_check.py [repo]   # the voice scan of every tracked markdown file

Output is the `== Voice` heading, each voice finding as `file:line: kind`, then the `voice:` status line, or `voice: skipped` when no
voice file is configured. A repo archived on GitHub prints one `skip REPO: archived on GitHub` line instead and exits 0.
Exit status is 1 when anything is flagged. It edits nothing.
Tests: python3 -m unittest test_fleet_check   (from this scripts/ folder)
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

from _fleet import load_local, read, tracked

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
    """True when the repo ships docs/VOICE.md, or the user has a voice file: OLIVERCODE_VOICE_FILE, `voiceFile` in olivercode.local.json, or ~/.claude/VOICE.md."""
    if (Path(repo) / "docs" / "VOICE.md").is_file():
        return True
    for named in (os.environ.get("OLIVERCODE_VOICE_FILE"), load_local().get("voiceFile")):
        if named and Path(named).expanduser().is_file():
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
    # "archived" when GitHub says the repo is. It runs OliverCode's scripts/lib/repo_state.py when this skill sits in a
    # checkout of it; a copy elsewhere has no lookup and skips nothing.
    script = Path(__file__).resolve().parents[3] / "scripts" / "lib" / "repo_state.py"
    state = None
    if script.is_file():
        try:
            done = subprocess.run([sys.executable, str(script), str(repo)], capture_output=True, text=True, timeout=60)
            last = done.stdout.strip().splitlines()[-1:] or [""]
            state = last[0] if done.returncode == 0 and last[0] == "archived" else None
        except (OSError, subprocess.SubprocessError):
            state = None
    if state:
        print(f"skip {repo.name}: {state} on GitHub")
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
