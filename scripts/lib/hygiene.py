"""Repo hygiene checks `olivercode maintain` runs across every repo under repoRoot: docs that trail the code, and a tracked document that names a file which changed long after the document did.
`NOSYNC` names the git folder a repo moved out of a synced place keeps, which `repo_state.fleet_repos` reads."""

from __future__ import annotations

import os
import re
from pathlib import Path
from lib import gitfiles

STALE_DAYS = 60
MAX_STALE_PER_REPO = 5
BACKTICK = re.compile(r"`([^`\s]+)`")
CODE_SUFFIXES = (".py", ".sh", ".js", ".mjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".cs", ".php", ".swift")  # code files: a repo holding one is asked for a system map

SF_DATALESS = 0x40000000  # macOS: the file's content lives in the cloud and reading it blocks on a download


def evicted(path: Path) -> bool:
    """True when a sync service evicted the file. Every check here skips such files, since reading one blocks."""
    try:
        return bool(getattr(os.stat(path), "st_flags", 0) & SF_DATALESS)
    except OSError:
        return True


NOSYNC = ".git.nosync"


def last_changed(repo: Path) -> dict[str, int]:
    """Commit time of each tracked path's latest change, from one `git log` pass."""
    times: dict[str, int] = {}
    stamp = 0
    # %x00 marks each commit's header: git paths cannot hold NUL, so a path such as "@types/x.d.ts" is never read as a header.
    # quotepath=false lists a non-ASCII name as it is; quoted, is_file cannot open it and the check drops it (#2483)
    for line in gitfiles.out(repo, "-c", "core.quotepath=false", "log", "--name-only", "--format=%x00%ct", "--no-renames", timeout=60).splitlines():
        if line.startswith("\0"):
            stamp = int(line[1:])
        elif line and line not in times:
            times[line] = stamp
    return times


def stale_docs(repo: Path) -> list[str]:
    """`doc names file (changed N days after it)` for each root or docs/ markdown file that trails a file it names."""
    times = last_changed(repo)
    out = []
    for doc in sorted(p for p in times if p.endswith(".md") and p.count("/") <= 1 and (p.startswith("docs/") or "/" not in p)):
        if not (repo / doc).is_file() or evicted(repo / doc):
            continue
        newest, newest_path = 0, ""
        for ref in BACKTICK.findall((repo / doc).read_text(errors="ignore")):
            ref = ref.rstrip(".,;:").split("#")[0]
            if ref != doc and ref in times and not ref.endswith(".md") and times[ref] > newest:
                newest, newest_path = times[ref], ref
        gap = (newest - times[doc]) // 86400 if newest else 0
        if gap > STALE_DAYS:
            out.append(f"{doc} names {newest_path}, which changed {gap} days after it")
    return out[:MAX_STALE_PER_REPO]
