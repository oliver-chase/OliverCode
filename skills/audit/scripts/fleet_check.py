#!/usr/bin/env python3
"""Failing tests, voice violations and board drift for one repo, as the audit's lean-fleet pass.

Usage:
    fleet_check.py [repo]                  # voice, plus board drift when the repo has a backlog config
    fleet_check.py --time [repo]           # also runs the repo's own validation once, behind load_guard, and times it
    fleet_check.py --fields-file F [repo]  # board drift from a saved `gh project field-list` JSON

Each line of output is a voice finding as `file:line`, a failed validation or a board difference.
Exit status is 1 when anything is flagged. It edits nothing.
Tests: python3 -m unittest test_fleet_check   (from this scripts/ folder)
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import load_guard
from _fleet import BACKLOG_SKILL, load_local, read, tracked, validation_command

BASELINE_SCRIPT = BACKLOG_SKILL / "scripts" / "check_kanban_baseline.py"
sys.path.append(str(BASELINE_SCRIPT.parent))  # the backlog checkers import each other by name, and the folder may be absent

CONTRAST = re.compile(
    r"\b(?:not\b[^.\n]{1,60}?,?\s*\bbut\b|rather than\b|instead of\b|less\b[^.\n]{1,40}?,\s*more\b|it is not about\b)"
    r"|,\s+not\s+(?:a|an|the|by|at|in|on|to|for|from|this|that|its|their|my|our|your)\b"
    r"|\band\s+not\s+(?:a|an|the|by|at|in|on|to|for|from|with)\b", re.I)
QUOTED = re.compile(r'"[^"\n]*"')
TEST_NAME = re.compile(r"^\s*def test_(?:\w*_)?(?:not|instead_of|rather_than)_")
SMALL = {"a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with", "vs", "is", "at", "by"}
CURLY = "‘’“”"


def run_validation(repo):
    """(seconds, passed, last line of output) for the repo's own validation, run once while the machine has room,
    or None when load_guard says to wait."""
    if load_guard.advice(os.getloadavg()[0], os.cpu_count() or 1)[0] == 0:
        return None
    start = time.monotonic()
    done = subprocess.run(validation_command(repo) or "false", cwd=repo, shell=True, capture_output=True, text=True)
    last = ((done.stdout + done.stderr).strip().splitlines() or [""])[-1][:120]
    return round(time.monotonic() - start, 1), done.returncode == 0, last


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
    """(file, line, kind) for each violation in a tracked markdown file, skipping fenced code, and for contrast framing
    in a Python file's test names and comments."""
    found = []
    for rel in files:
        if rel.endswith(".py"):
            for n, line in enumerate(read(repo, rel).splitlines(), 1):
                comment = line.strip().startswith("#") and CONTRAST.search(QUOTED.sub('', line))
                if comment or TEST_NAME.search(line):
                    found.append((rel, n, "contrast framing"))
            continue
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


def board_drift(repo, fields_file):
    """(board name, differences from shared/kanban-baseline.json), reusing the backlog checker. None without a board."""
    config_path = Path(repo) / "docs" / "backlog-config.json"
    if not fields_file and not config_path.is_file():
        return None
    try:
        config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else None
        name = f"{config['repoOwner']}/{config['repoName']}" if config else "the saved board"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return "docs/backlog-config.json", None, f"unreadable backlog config: {exc}"
    if not Path(BASELINE_SCRIPT).is_file():
        return name, None, "the backlog skill is not installed beside this one"
    try:
        import check_kanban_baseline as mod
        if config:
            import check_board_hygiene as hygiene
            hygiene.verify_config(config, config_path)  # a fork's inherited config names another repo's board
        fields = json.loads(Path(fields_file).read_text(encoding="utf-8")) if fields_file else mod.read_fields_from_gh(config)
        return name, mod.check_baseline(fields, mod.load_baseline()), ""
    except (SystemExit, OSError, ValueError) as exc:
        return name, None, str(exc)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", nargs="?", default=".")
    parser.add_argument("--time", action="store_true", help="run the repo's tests and report the runtime")
    parser.add_argument("--fields-file", help="saved board field list, in place of a gh call")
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
    problems = 0

    if args.time:
        print("== Tests")
        result = run_validation(repo)
        if result is None:
            print("tests: not run, the machine is busy. Ask again in five minutes")
        else:
            seconds, passed, last = result
            print(f"tests: the repo's validation {'passed' if passed else 'failed'} in {seconds}s" + ("" if passed else f": {last}"))
            problems += 0 if passed else 1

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
    problems += len(findings)

    print("== Board")
    drift = board_drift(repo, args.fields_file)
    if drift is None:
        print("board: no backlog config, not checked")
    else:
        name, diffs, failure = drift
        if diffs is None:
            print(f"board: not checked ({failure})")
        else:
            for d in diffs:
                print(f"{name}: {d}")
            print(f"board: {len(diffs)} difference(s) from shared/kanban-baseline.json" if diffs else "board: matches the baseline")
            problems += len(diffs)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
