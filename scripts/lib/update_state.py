"""The checks `olivercode update` makes before it pulls. Each refusal names the one command that fixes it.

Only a change to a tracked file makes the checkout dirty. A per-user file the checkout keeps untracked or ignored,
such as olivercode.local.json or docs/LESSONS.jsonl, never blocks an update unless the release adds a file at the
same path. Every fix runs without write access to origin, so a user who cannot push is never told to push (#762).
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
try:
    from lib import gitfiles
except ImportError:  # loaded bare, with scripts/lib on the path
    import gitfiles

LOCAL_BRANCH = "olivercode-local"


def _git_path(root: Path, name: str) -> Path:
    out = Path(gitfiles.run(root, "rev-parse", "--git-path", name).stdout.strip())
    return out if out.is_absolute() else root / out


def _lines(proc: subprocess.CompletedProcess) -> set[str]:
    return {line for line in proc.stdout.splitlines() if line.strip()}


def _free_branch(root: Path) -> str:
    """The first olivercode-local branch name this checkout does not use yet."""
    name, n = LOCAL_BRANCH, 1
    while gitfiles.run(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0:
        n += 1
        name = f"{LOCAL_BRANCH}-{n}"
    return name


def detached(root: Path) -> bool:
    """True when HEAD names no branch, as a steady copy on the stable tag does. Such a checkout moves to the tag, not a pull (#1611)."""
    return gitfiles.run(root, "symbolic-ref", "-q", "HEAD").returncode != 0


def stable_commit(root: Path) -> str | None:
    """The commit the fetched stable tag names, or None when origin has no stable tag (#1611)."""
    out = gitfiles.run(root, "rev-parse", "--verify", "--quiet", "refs/tags/stable^{commit}")
    return out.stdout.strip() if out.returncode == 0 else None


def version_label(root: Path, rev: str) -> str:
    """`v2.0.0 (abc1234)`: the VERSION file at REV, with the short commit, so an update names the versions it moved between (#1611)."""
    version = gitfiles.run(root, "show", f"{rev}:VERSION").stdout.strip()
    return f"v{version} ({rev[:7]})" if version else rev[:7]


def move_to_stable(root: Path) -> tuple[str, str] | None:
    """Check out the stable tag's commit and return (old HEAD, new HEAD), or None when git refused (#1611).
    `checkout` leaves a tracked edit alone, so the caller has already refused a dirty checkout."""
    old = gitfiles.run(root, "rev-parse", "HEAD").stdout.strip()
    if gitfiles.run(root, "checkout", "--quiet", "--detach", "refs/tags/stable").returncode != 0:
        return None
    return old, gitfiles.run(root, "rev-parse", "HEAD").stdout.strip()


def upstream(root: Path) -> str:
    """The branch this checkout tracks, or origin/main when none is set (#1032)."""
    out = gitfiles.run(root, "rev-parse", "--abbrev-ref", "@{u}")
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "origin/main"


def ahead_commits(root: Path) -> list[str]:
    """One line per commit this checkout holds that its upstream lacks, as `SHA AUTHOR: subject`. Empty when there are none or no upstream is known (#785, #1032)."""
    out = gitfiles.run(root, "log", "--format=%h %an: %s", f"{upstream(root)}..HEAD")
    return [line for line in out.stdout.splitlines() if line.strip()] if out.returncode == 0 else []


def ahead_fix(root: Path) -> str:
    """The one command that moves this checkout's local commits to a branch and leaves it level with its upstream. It needs no write access to origin (#785)."""
    q = shlex.quote(str(root))
    return f"git -C {q} branch {_free_branch(root)} && git -C {q} reset --keep {upstream(root)}"


def rewritten(root: Path) -> bool:
    """True when the remote history was rewritten: the upstream holds a replaced copy of a commit this checkout holds, matched by subject (#1032).
    A local commit beside an ordinary release shares no subject with it, so it is not a rewrite and stays refused (#785).
    Reads refs already fetched, so the caller fetches first."""
    up = upstream(root)
    theirs = gitfiles.run(root, "log", "--format=%s", f"HEAD..{up}")
    mine = gitfiles.run(root, "log", "--format=%s", f"{up}..HEAD")
    if theirs.returncode != 0 or mine.returncode != 0:
        return False
    return bool(_lines(mine) & _lines(theirs))


def realign(root: Path) -> tuple[str, str] | None:
    """Save the old main to a free backup branch and reset to the upstream. Returns (backup branch, upstream), or None when git refused (#1032).
    `reset --keep` leaves a tracked edit alone, so the caller has already refused a dirty checkout."""
    target = upstream(root)
    backup = _free_branch(root)
    if gitfiles.run(root, "branch", backup).returncode != 0 or gitfiles.run(root, "reset", "--keep", target).returncode != 0:
        return None
    return backup, target


def _untracked_clash(root: Path, incoming: set[str], q: str) -> tuple[str, str] | None:
    """The refusal when the release adds a path this checkout already holds untracked, with the stash that moves it aside."""
    blocked = sorted(incoming & _lines(gitfiles.run(root, "ls-files", "--others", "--exclude-standard")))
    if not blocked:
        return None
    paths = " ".join(shlex.quote(p) for p in blocked)
    return (f"the release adds {', '.join(blocked)}, which this checkout already holds as an untracked file",
            f"git -C {q} stash push --include-untracked -m 'before olivercode update' -- {paths}")


def problem(root: Path) -> tuple[str, str] | None:
    """(what is wrong, the one command that fixes it), or None when the checkout can fast-forward or move to the stable tag."""
    q = shlex.quote(str(root))
    if _git_path(root, "rebase-merge").exists() or _git_path(root, "rebase-apply").exists():
        return ("a rebase is in progress", f"git -C {q} rebase --abort")
    if _git_path(root, "MERGE_HEAD").exists():
        return ("a merge is in progress", f"git -C {q} merge --abort")
    if gitfiles.run(root, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return ("the checkout has uncommitted changes to tracked files",
                f"git -C {q} stash push -m 'before olivercode update'")
    if detached(root):  # a steady copy on the stable tag moves to the tag, which origin moves by hand (#1611)
        if gitfiles.run(root, "fetch", "--quiet", "--tags", "--force").returncode != 0:
            return ("could not fetch from origin", f"git -C {q} fetch --tags --force")
        if stable_commit(root) is None:
            return ("origin has no stable tag to move this checkout to", f"git -C {q} switch main")
        return _untracked_clash(root, _lines(gitfiles.run(root, "diff", "--name-only", "HEAD", "refs/tags/stable")), q)
    if gitfiles.run(root, "rev-parse", "--abbrev-ref", "@{u}").returncode != 0:
        return ("this branch has no upstream to pull from", f"git -C {q} branch --set-upstream-to=origin/main")
    if gitfiles.run(root, "fetch", "--quiet").returncode != 0:
        return ("could not fetch from origin", f"git -C {q} fetch")
    behind = int(gitfiles.run(root, "rev-list", "--count", "HEAD..@{u}").stdout.strip() or 0)
    held = ahead_commits(root)
    if held and not rewritten(root):  # a checkout that holds commits origin lacks is refused, and the fix moves them to a branch (#785)
        more = f", and origin has {behind} more" if behind else ""
        return (f"{len(held)} commit(s) on this checkout are not on origin{more}: {'; '.join(held)}. The fix keeps them on a local branch, "
                "needs no write access to origin, and leaves the checkout level with origin/main", ahead_fix(root))
    incoming = _lines(gitfiles.run(root, "diff", "--name-only", "HEAD", "@{u}")) if behind else set()
    return _untracked_clash(root, incoming, q)

