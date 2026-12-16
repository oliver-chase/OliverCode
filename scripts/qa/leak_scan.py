#!/usr/bin/env python3
"""Leak scan: does a clone carry the owner's data? (#559)

Usage: leak_scan.py [REPO]            scan the tracked files and every reachable commit
       leak_scan.py [REPO] --release DIR   write the repo's tracked files to DIR as one commit with a neutral author, then scan DIR

The identifiers come from the repo itself by the rule of skills/audit/scripts/portability.py::identifiers: each commit
author's full name and personal address, the address local part and domain, and the owner segment of the origin remote;
the home folder of the user running the scan is added. The files that must name the board (BOARD_FILES) may carry the
owner's handle. The report names each file and commit, counts hits and counts the identifiers too short or generic to
search, and never prints an identifier. Exits 2 when REPO is not the top folder of a git repository, 1 on any hit in a
tracked file outside BOARD_FILES, and 0 otherwise. Commits and author identities in history are counted and are fixed
by the single-commit release, which is scanned the same way.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib import gitfiles  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "audit" / "scripts"))
import portability  # noqa: E402

BOARD_FILES = ("docs/backlog-config.json",)
NEUTRAL_AUTHOR = ("OliverCode Release", "release" + chr(64) + "example.invalid")


def identifiers(repo: Path) -> tuple[list[str], int]:
    """(the identifiers to search, how many could not be searched): the portability rule, plus the home folder of the user running the scan."""
    ids, skipped = portability.identifiers(repo)
    return sorted({*ids, str(Path.home()).lower()}), skipped


def _pattern(ids: list[str]):
    return re.compile("|".join(re.escape(i) for i in ids), re.I) if ids else None


def tracked_hits(repo: Path, pat) -> list[str]:
    """The tracked files of `repo` whose text matches `pat`, none when there is no pattern."""
    if not pat:
        return []
    return [n for n in gitfiles.tracked_files(repo)
            if (repo / n).is_file() and pat.search((repo / n).read_text(encoding="utf-8", errors="ignore"))]


def scan(repo: Path) -> dict:
    """{'files': [paths], 'commits': [short hashes], 'authors': N, 'board': [paths]} for a repo."""
    ids, skipped = identifiers(repo)
    pat = _pattern(ids)
    out = {"files": [], "board": [], "commits": [], "authors": 0, "unsearched": skipped, "unreadable": 0}
    if not pat:
        return out
    for name in tracked_hits(repo, pat):
        (out["board"] if name in BOARD_FILES else out["files"]).append(name)
    out["authors"] = len({l for l in gitfiles.out(repo, "log", "--all", "--format=%an\t%ae").splitlines()
                          if pat.search(l)})
    for entry in gitfiles.out(repo, "-c", "core.quotepath=false", "log", "--all", "-p", "--no-renames", "--format=%x01%h%x02%B%x02", "--no-color").split("\x01")[1:]:
        head, msg, body = entry.split("\x02", 2)
        added = "\n".join(l for l in body.splitlines() if l.startswith("+") and not l.startswith("+++"))
        files = re.findall(r"^diff --git a/(.+) b/\1$", body, re.M)
        diff_hit = pat.search(added)
        if diff_hit:
            out["unreadable"] += not files
        if pat.search(msg) or (diff_hit and (not files or not all(f in BOARD_FILES for f in files))):
            out["commits"].append(head)
    return out


def release(repo: Path, dest: Path) -> Path:
    """Tracked files of `repo` as one commit with a neutral author in `dest`."""
    if dest.exists() and any(dest.iterdir()):
        raise SystemExit(f"{dest} is not empty, so nothing was written. Pass an empty or new folder.")
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(["git", "-C", str(repo), "archive", "HEAD"], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": NEUTRAL_AUTHOR[0], "GIT_AUTHOR_EMAIL": NEUTRAL_AUTHOR[1],
           "GIT_COMMITTER_NAME": NEUTRAL_AUTHOR[0], "GIT_COMMITTER_EMAIL": NEUTRAL_AUTHOR[1]}
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--no-verify", "-m", "Public release"]):
        subprocess.run(["git", "-C", str(dest), *args], check=True, env=env, capture_output=True)
    return dest


def report(result: dict) -> str:
    lines = [f"{len(result['files'])} tracked file(s) carry an owner identifier outside the board files",
             *[f"  {f}" for f in result["files"]],
             f"{len(result['commits'])} commit(s) add one outside the board files",
             *[f"  {c}" for c in result["commits"]],
             f"{result['authors']} author identity line(s) in history name the owner",
             f"{result['unsearched']} identifier(s) could not be searched (under five characters, generic or inside the repo name); check them by hand"]
    if result["unreadable"]:
        lines.append(f"{result['unreadable']} commit(s) hold a hit but list no readable file name, and are counted above")
    if result["board"]:
        lines.append("Files that must name the board (a fork replaces them with `olivercode backlog-setup --apply`): "
                     + ", ".join(result["board"]))
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    args = [a for a in argv if a != "--release"]
    repo = Path(args[0] if args and not (argv[0] == "--release") else ".").resolve()
    top = gitfiles.out(repo, "rev-parse", "--show-toplevel").strip()
    if not top or Path(top).resolve() != repo:
        print(f"leak_scan: {repo} is not the top folder of a git repository, so nothing was scanned.", file=sys.stderr)
        return 2
    if "--release" in argv:
        if argv.index("--release") + 1 >= len(argv):
            print(__doc__.strip())
            return 2
        dest = Path(argv[argv.index("--release") + 1])
        # the release is scanned with the identifiers of the source repo it came from
        source_ids = identifiers(repo)[0]
        out = release(repo, dest)
        hits = [n for n in tracked_hits(out, _pattern(source_ids)) if n not in BOARD_FILES]
        print(f"Release written to {out} as one commit with a neutral author. {len(hits)} file(s) still carry an owner identifier.")
        for h in hits:
            print(f"  {h}")
        return 1 if hits else 0
    result = scan(repo)
    print(report(result))
    return 1 if result["files"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
