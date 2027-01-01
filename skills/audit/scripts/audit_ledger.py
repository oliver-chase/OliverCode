#!/usr/bin/env python3
"""The audit ledger: which files an audit already read, so the next audit reads only what changed.

Usage:
    audit_ledger.py [repo] --pending            # files new or changed since the ledger, then their count, total lines, the files left out and the paths gone
    audit_ledger.py [repo] --pending --all      # every tracked file, ignoring the ledger, for a read of everything
    audit_ledger.py [repo] --batches N          # the pending files in batches of about N lines, one batch per reader (--all batches every file); its last line names the files left out
    audit_ledger.py [repo] --mark FILE          # record the files listed in FILE (one path per line) at HEAD; a file with uncommitted changes is refused, exit 1
    audit_ledger.py [repo] --mark FILE --findings N   # also add a run line with today's date and the finding count
    audit_ledger.py [repo] --reject FILE --claim TEXT        # remember a claim a fresh reader refuted, against FILE's current hash
    audit_ledger.py [repo] --check-claim FILE --claim TEXT   # exit 1 and name the earlier rejection when FILE is unchanged since
The ledger is docs/AUDITED.txt: `# run DATE findings N files M` lines, oldest first, then one `blob-hash path`
line per file read, sorted. It is written in the audit's own worktree when the audit runs in a linked worktree of the target's repo. A file counts as read
while its blob hash is unchanged, so an edit, a rename or a new file is pending and nothing else is.
Tests: python3 -m unittest test_audit_ledger
"""

from datetime import date
import re
import sys
from pathlib import Path

from _fleet import GitError, git, scan_root
from portability import text_of

LEDGER = "docs/AUDITED.txt"
SKIP = (LEDGER,)


def blobs(repo):
    """{path: blob hash} for every file at HEAD. Raises GitError when git cannot list them, so a git fault is never read as nothing left to read."""
    out = {}
    # -z keeps a non-ASCII path as its real name; without it git prints an octal-quoted form
    # that a --mark listing of real names never matches.
    for line in git(repo, "ls-tree", "-r", "-z", "HEAD", strict=True).split("\0"):
        if "\t" not in line:
            continue
        meta, path = line.split("\t", 1)
        out[path] = meta.split()[2]
    return {p: h for p, h in out.items() if p not in SKIP and not p.endswith((".png", ".jpg", ".ico", "package-lock.json"))}


def _common_dir(path):
    return git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()


def ledger_file(repo):
    """The ledger's file. A target that is a linked worktree, such as a story's, keeps its own, whichever checkout the command started from,
    and so does an audit run in a linked worktree of the target's repo: the record lands with the story and never dirties the installed checkout."""
    if git(repo, "rev-parse", "--path-format=absolute", "--git-dir").strip() != _common_dir(repo):
        return Path(repo) / LEDGER
    here = git(".", "rev-parse", "--show-toplevel").strip()
    if here and Path(here).resolve() != Path(repo).resolve() and _common_dir(here) == _common_dir(repo):
        return Path(here) / LEDGER
    return Path(repo) / LEDGER


def read_ledger(repo):
    f = ledger_file(repo)
    pairs = [l.split(" ", 1) for l in f.read_text(encoding="utf-8").splitlines() if " " in l and not l.startswith("#")] if f.exists() else []
    return {path: h for h, path in pairs}


def run_lines(repo):
    """The ledger's `# run` lines, oldest first. They record each audit's date and finding count."""
    f = ledger_file(repo)
    return [l for l in f.read_text(encoding="utf-8").splitlines() if l.startswith("# run ")] if f.exists() else []


def _claim(text):
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def rejections(repo):
    """[(blob, path, claim)] from the ledger's `# rejected BLOB PATH :: CLAIM` lines."""
    f = ledger_file(repo)
    out = []
    for l in f.read_text(encoding="utf-8").splitlines() if f.exists() else []:
        if l.startswith("# rejected ") and " :: " in l:
            head, claim = l[len("# rejected "):].split(" :: ", 1)
            blob, _, path = head.partition(" ")
            out.append((blob, path, claim))
    return out


def earlier_rejection(repo, path, claim):
    """The earlier rejection of this claim on this file, while the file's blob is unchanged, else None."""
    h = blobs(repo).get(path)
    return next((f"rejected earlier: {c} ({path})" for b, p, c in rejections(repo) if p == path and b == h and c == _claim(claim)), None)


def reject(repo, path, claim):
    """Remember a rejected claim against the file's current blob, so a later audit of the unchanged file does not refile it."""
    h = blobs(repo).get(path)
    if h is None:
        return False
    if not earlier_rejection(repo, path, claim):
        write_ledger(repo, read_ledger(repo), extra=[(h, path, _claim(claim))])
    return True


def write_ledger(repo, entries, run=None, extra=(), live=None):
    """Write the entries, keeping every earlier run line and every rejection whose file is unchanged, and appending `run` when given.
    `live` is HEAD's blobs, read here when the caller has not read them."""
    f = ledger_file(repo)
    runs = run_lines(repo) + ([run] if run else [])
    live = blobs(repo) if live is None else live
    kept = [r for r in rejections(repo) + list(extra) if live.get(r[1]) == r[0]]
    kept = [r for i, r in enumerate(kept) if r not in kept[:i]]
    f.parent.mkdir(exist_ok=True)
    f.write_text("".join(f"{r}\n" for r in runs) + "".join(f"# rejected {b} {p} :: {c}\n" for b, p, c in kept)
                 + "".join(f"{h} {p}\n" for p, h in sorted(entries.items())), encoding="utf-8")


def left_out_reason(repo, path):
    """Why no reader can read this file as text, or None. A minified library is named by its name, a file with a zero byte by its bytes."""
    if path.endswith((".min.js", ".min.css")):
        return "minified"
    f = Path(repo) / path
    return "binary" if f.is_file() and text_of(f) is None else None


def split(repo, everything=False):
    """([paths], {path: reason}): the files new or changed since the ledger that a reader can read, then the ones it leaves out and why.
    `everything` ignores the ledger and lists every file."""
    have, now = ({} if everything else read_ledger(repo)), blobs(repo)
    rows, left = [], {}
    for p in sorted(p for p, h in now.items() if have.get(p) != h):
        why = left_out_reason(repo, p)
        if why:
            left[p] = why
        else:
            rows.append(p)
    return rows, left


def pending(repo, everything=False):
    """The files new or changed since the ledger that a reader can read. `everything` ignores the ledger and lists every file."""
    return split(repo, everything)[0]


def line_count(repo, path):
    f = Path(repo) / path
    return len(f.read_text(encoding="utf-8", errors="ignore").splitlines()) if f.is_file() else 0


def batches(repo, size, everything=False):
    """The pending files as [(paths, lines)], in path order so a folder's files stay together. A batch closes
    before it passes `size` lines, and a file longer than `size` gets a batch of its own."""
    out, cur, n = [], [], 0
    for p in pending(repo, everything):
        k = line_count(repo, p)
        if cur and n + k > size:
            out.append((cur, n))
            cur, n = [], 0
        cur.append(p)
        n += k
    if cur:
        out.append((cur, n))
    return out


def gone(repo):
    """Ledger paths no longer at HEAD. Each is named here until the next mark drops it."""
    now = blobs(repo)
    return sorted(p for p in read_ledger(repo) if p not in now)


def differs_from_head(repo):
    """The tracked paths whose working copy differs from HEAD. Marking one would record a HEAD version the builder has not committed."""
    return set(p for p in git(repo, "diff", "--no-renames", "--name-only", "-z", "HEAD").split("\0") if p)


def unmarkable(repo, paths):
    """{path: why} for the listed paths `mark` will not record."""
    now, dirty = blobs(repo), differs_from_head(repo)
    return {p: "it is not at HEAD" if p not in now else "it has an uncommitted change" for p in paths if p not in now or p in dirty}


def mark(repo, paths, findings=None, today=None):
    """Record each listed path that exists at HEAD and has no uncommitted change, and return how many were recorded. With `findings`,
    also add a run line holding today's date, the finding count and the number of files read."""
    now, have = blobs(repo), read_ledger(repo)
    no = unmarkable(repo, paths)
    recorded = [p for p in paths if p not in no]
    for p in recorded:
        have[p] = now[p]
    run = None
    if findings is not None:
        run = f"# run {today or date.today().isoformat()} findings {int(findings)} files {len(recorded)}"
    write_ledger(repo, {p: h for p, h in have.items() if p in now}, run, live=now)
    return len(recorded)


def main(argv):
    args = argv[1:]
    repo = scan_root([a for i, a in enumerate(args) if not (a.startswith("--") or (i and args[i - 1] in ("--mark", "--findings", "--batches", "--reject", "--check-claim", "--claim")))], Path("."))
    everything = "--all" in args
    if "--pending" in args:
        rows, left = split(repo, everything)
        lines = sum(line_count(repo, p) for p in rows)
        print("\n".join(rows))
        total = len(blobs(repo))
        note = " (--all: ignored the ledger)" if everything else ("" if read_ledger(repo) else " (no ledger yet: a full audit)")
        print(f"pending: {len(rows)} of {total} files, {lines} lines{note}")
        for p, why in left.items():
            print(f"left out: {p} ({why})")
        for p in gone(repo):
            print(f"gone since the audit: {p}")
        return 0
    if "--batches" in args:
        size = int(args[args.index("--batches") + 1])
        found = batches(repo, size, everything)
        for i, (paths, n) in enumerate(found, 1):
            print(f"# batch {i}: {len(paths)} files, {n} lines")
            print("\n".join(paths))
        left = ", ".join(f"{p} ({why})" for p, why in split(repo, everything)[1].items())
        print(f"batches: {len(found)} of about {size} lines, {sum(len(b) for b, _ in found)} files, {sum(n for _, n in found)} lines"
              + (f"; left out: {left}" if left else ""))
        return 0
    if "--mark" in args:
        # One path per line: a path may hold spaces, such as "01 - Skills/a/SKILL.md".
        listing = [l.strip() for l in Path(args[args.index("--mark") + 1]).read_text(encoding="utf-8").splitlines() if l.strip()]
        findings = args[args.index("--findings") + 1] if "--findings" in args else None
        print(f"marked {mark(repo, listing, findings=findings)} file(s)")
        dirty = differs_from_head(repo)
        stale = [p for p in listing if p in dirty]
        for p in stale:
            print(f"{p}: commit it first, then mark")
        return 1 if stale else 0
    if "--reject" in args or "--check-claim" in args:
        flag = "--reject" if "--reject" in args else "--check-claim"
        path, claim = args[args.index(flag) + 1], args[args.index("--claim") + 1] if "--claim" in args else ""
        if flag == "--reject":
            print("rejection recorded" if reject(repo, path, claim) else f"{path} is not at HEAD, nothing recorded")
            return 0
        found = earlier_rejection(repo, path, claim)
        print(found or "no earlier rejection")
        return 1 if found else 0
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
