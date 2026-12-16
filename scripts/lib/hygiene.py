"""Repo hygiene checks `olivercode maintain` runs across every repo under repoRoot.

Four checks, run through git and the standard library:

- sync-conflict copies: a sync tool or Finder leaves "name 2.ext" beside "name.ext" when two writers collide.
  A byte-identical copy is deleted, a differing copy older than its original moves to `<repoRoot>/_archive/stray-copies`,
  and a differing copy newer than its original is left for the owner.
- git data inside a synced folder: `.git` moves to `.git.nosync` (sync services skip that suffix) and a symlink keeps
  git working, so a sync tool can never evict, duplicate or half-sync the object store.
- docs that trail the code: a tracked document that names a file which changed long after the document did.
- dead weight: a CSV column blank in every row, a file nothing names and nobody edited for 60 days, a v1 file beside its v2 (#2006).
  `dead_weight` lists each with a recommendation and removes nothing.
"""

from __future__ import annotations

import csv
import filecmp
import io
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from lib import gitfiles
from lib.limits import TEST_FILE

COPY_NAME = re.compile(r"^(?P<stem>.+?) (?P<n>[1-9]\d{0,2})(?P<ext>\.[^./ ]+)?$")  # up to 999, so a dated name such as "Report 2024" is not a copy (#2046)
STALE_DAYS = 60
MAX_STALE_PER_REPO = 5
MIN_ROWS = 20  # a CSV column blank in every one of at least this many rows is dead weight
MAX_READ = 2_000_000  # shortcut: a file over 2 MB is neither scanned for readers nor read as CSV, when to upgrade: a repo that keeps its data in such files
VERSIONED = re.compile(r"^(?P<stem>.+?)[-_.]v(?P<n>\d+)(?P<ext>\.[^./]+)?$")  # the separator is required, so "csv1.py" is not version 1 of "cs" (#2046)
BACKTICK = re.compile(r"`([^`\s]+)`")
CODE_SUFFIXES = (".py", ".sh", ".js", ".mjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".cs", ".php", ".swift")  # code files: a file's stem counts as a reader in dead_weight, and a repo holding one is asked for a system map


@dataclass
class Copy:
    path: Path
    original: Path
    verdict: str  # identical, older, newer


SF_DATALESS = 0x40000000  # macOS: the file's content lives in the cloud and reading it blocks on a download


def evicted(path: Path) -> bool:
    """True when a sync service evicted the file. Every check here skips such files, since reading one blocks."""
    try:
        return bool(getattr(os.stat(path), "st_flags", 0) & SF_DATALESS)
    except OSError:
        return True


def original_of(rel: str) -> str | None:
    """The path a numbered copy was made from, or None when the name is not a copy name."""
    parent, _, name = rel.rpartition("/")
    m = COPY_NAME.match(name)
    if not m:
        return None
    original = m.group("stem") + (m.group("ext") or "")
    return f"{parent}/{original}" if parent else original


def download(paths: list[Path], seconds: int = 30) -> None:
    """Read each file once so the sync service downloads it, eight at a time. A file that takes too long stays evicted."""
    def read(path: Path) -> None:
        try:
            subprocess.run(["cat", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=seconds)
        except (subprocess.TimeoutExpired, OSError):
            pass
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(read, paths))


def stray_copies(repo: Path, fetch=None) -> list[Copy]:
    """Untracked numbered copies whose original exists, each judged against that original.
    `fetch(paths)` downloads evicted files first. Without it, or when a file stays evicted, the copy is left for the owner."""
    pairs = []
    for rel in gitfiles.out(repo, "ls-files", "--others", "--exclude-standard", "-z", timeout=60).split("\0"):
        original = original_of(rel) if rel else None
        path, source = repo / rel, repo / (original or "")
        if original and path.is_file() and source.is_file():
            pairs.append((path, source))
    if fetch:
        gone = [p for pair in pairs for p in pair if evicted(p)]
        if gone:
            fetch(gone)
    found = []
    for path, source in pairs:
        if evicted(path) or evicted(source):
            verdict = "newer"  # unreadable without a download, so it stays for the owner
        elif filecmp.cmp(path, source, shallow=False):  # compares in chunks, so a large pair is not loaded whole (#1886)
            verdict = "identical"
        else:
            verdict = "older" if path.stat().st_mtime <= source.stat().st_mtime else "newer"
        found.append(Copy(path, source, verdict))
    return found


def _free_name(dest: Path) -> Path:
    """DEST, or DEST.N when it exists: an archived copy is the only one of its version, so a second move never replaces it."""
    n = 0
    free = dest
    while free.exists():
        n += 1
        free = dest.with_name(f"{dest.name}.{n}")
    return free


def clear_copies(repo: Path, archive: Path, copies: list[Copy]) -> None:
    """Delete identical copies and archive older ones. A newer copy stays."""
    for c in copies:
        if c.verdict == "identical":
            c.path.unlink()
        elif c.verdict == "older":
            dest = archive / "stray-copies" / repo.name / c.path.relative_to(repo)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(c.path), str(_free_name(dest)))


NOSYNC = ".git.nosync"


EXCLUDE_LINE = "/" + NOSYNC


def _excluded(repo: Path) -> bool:
    exclude = repo / NOSYNC / "info" / "exclude"
    return exclude.is_file() and EXCLUDE_LINE in exclude.read_text(errors="ignore").splitlines()


def _exclude(repo: Path) -> None:
    """Tell git to ignore `.git.nosync`, which it would otherwise list as untracked content for `git add .` to pick up."""
    if _excluded(repo):
        return
    exclude = repo / NOSYNC / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    with open(exclude, "a", encoding="utf-8") as f:
        f.write(("" if not exclude.stat().st_size or exclude.read_text().endswith("\n") else "\n") + EXCLUDE_LINE + "\n")


def _link_copies(repo: Path) -> list[Path]:
    """Copies of the `.git` link that a sync service made, such as ".git 2"."""
    return [c for c in repo.glob(".git [0-9]*") if c.is_symlink() and os.readlink(c) == NOSYNC]


def _stray_git_dirs(repo: Path) -> list[Path]:
    """`.git N` folders a sync service left beside the link: small ones that hold no object store, refs or hooks."""
    found = []
    for c in repo.glob(".git [0-9]*"):
        if not c.is_dir() or c.is_symlink():
            continue
        inside = list(c.rglob("*"))
        size = sum(p.stat().st_size for p in inside if p.is_file() and not p.is_symlink())
        if not any(p.name in ("objects", "refs", "hooks") for p in inside) and size < 1_000_000:
            found.append(c)
    return found


def _clear_strays(repo: Path, archive: Path | None) -> None:
    """Drop the link copies and the empty stray folders. A stray folder holding files moves to the archive, or stays."""
    for copy in _link_copies(repo):
        copy.unlink()
    for folder in _stray_git_dirs(repo):
        if not any(p.is_file() or p.is_symlink() for p in folder.rglob("*")):
            shutil.rmtree(folder)
        elif archive is not None:
            dest = archive / "stray-copies" / repo.name / folder.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(folder), str(_free_name(dest)))


def git_protected(repo: Path) -> bool:
    """True when `.git` is a symlink to a `.git.nosync` folder that git ignores, with no sync copies left beside it."""
    return ((repo / ".git").is_symlink() and (repo / NOSYNC).is_dir() and _excluded(repo)
            and not _link_copies(repo) and not _stray_git_dirs(repo))


def protect_git(repo: Path, archive: Path | None = None) -> str:
    """Move `.git` to `.git.nosync`, link it back and make git ignore it. Returns '' on success, else why nothing changed.
    Copies a sync service left beside the link are cleared, and `archive` receives any that hold files."""
    git, nosync = repo / ".git", repo / NOSYNC
    if nosync.is_dir() and not git.exists() and not git.is_symlink():
        # a sync service renamed the link to ".git 2": drop those copies and link again
        _clear_strays(repo, archive)
        git.symlink_to(NOSYNC)
        _exclude(repo)
        return "" if gitfiles.out(repo, "rev-parse", "--git-dir", timeout=60).strip() else "git did not work through the restored link"
    if git.is_symlink() and nosync.is_dir():
        _clear_strays(repo, archive)
        _exclude(repo)
        return ""
    if git.is_symlink() or not git.is_dir():
        return "not a plain .git folder"
    if nosync.exists():
        return f"{NOSYNC} already exists"
    if any(git.glob("*.lock")):
        return "a git operation is running (lock file in .git)"
    git.rename(nosync)
    git.symlink_to(NOSYNC)
    if gitfiles.out(repo, "rev-parse", "--git-dir", timeout=60).strip():
        _exclude(repo)
        return ""
    git.unlink()
    nosync.rename(git)
    return "git did not work through the link, so it was undone"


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


def _blank_columns(body: bytes) -> list[str]:
    """The header names of the columns blank in every row of the CSV BODY, when it has at least MIN_ROWS rows."""
    rows = list(csv.reader(io.StringIO(body.decode(errors="ignore"), newline="")))
    if len(rows) <= MIN_ROWS:
        return []
    head, body = rows[0], rows[1:]
    return [name or f"column {i + 1}" for i, name in enumerate(head) if all(not (row[i].strip() if i < len(row) else "") for row in body)]


def dead_weight(repo: Path, now: float) -> list[str]:
    """One `item: why, recommendation` line per blank CSV column, unread untouched file and replaced v1 twin. A file with a reader or an edit
    under STALE_DAYS old is not listed. Nothing is removed."""
    times = last_changed(repo)
    tracked = [p for p in times if (repo / p).is_file() and not evicted(repo / p)]
    text = {rel: (repo / rel).read_bytes() for rel in tracked if (repo / rel).stat().st_size <= MAX_READ}  # each file is read once, for the CSV columns and the readers
    out = []
    for rel in sorted(p for p in text if p.endswith(".csv")):
        if blank := _blank_columns(text[rel]):
            out.append(f"{rel}: column(s) {', '.join(blank)} blank in every row, recommend delete the column(s) and keep the rest")
    names = {}
    for rel in tracked:
        if m := VERSIONED.match(Path(rel).name):
            names.setdefault((str(Path(rel).parent), m["stem"], m["ext"] or ""), {})[int(m["n"])] = rel
    for versions in names.values():
        for n in sorted(versions)[:-1]:
            out.append(f"{versions[n]}: replaced by {versions[max(versions)]}, recommend delete (git keeps its history) or archive")
    old = []
    for rel in sorted(tracked):
        name = Path(rel).name
        if name.startswith(".") or name.isupper() or name.split(".")[0].isupper() or "/" not in rel:  # dotfiles, README-style names and the repo root are entry points
            continue
        if TEST_FILE.search(name):  # a test in any language is never dead weight
            continue
        if now - max(times[rel], (repo / rel).stat().st_mtime) < STALE_DAYS * 86400:
            continue
        old.append(rel)
    wanted: set[bytes] = set()
    file_patterns: dict[str, list[bytes]] = {}
    for rel in old:
        name = Path(rel).name
        pattern = name.encode()
        wanted.add(pattern)
        if rel not in file_patterns:
            file_patterns[rel] = []
        file_patterns[rel].append(pattern)
        if name.endswith(CODE_SUFFIXES):
            stem_pattern = Path(rel).stem.encode()
            wanted.add(stem_pattern)
            file_patterns[rel].append(stem_pattern)
    readers: dict[bytes, set[str]] = {}  # pattern -> the files whose body names it, built in one pass over the bodies
    for other, body in text.items():
        for pattern in wanted:
            if pattern in body:
                readers.setdefault(pattern, set()).add(other)
    for rel in old:
        has_reader = False
        for pattern in file_patterns[rel]:
            if readers.get(pattern, set()) - {rel}:
                has_reader = True
                break
        if not has_reader:
            out.append(f"{rel}: no reader and no edit for {STALE_DAYS} days, recommend archive")
    return out
