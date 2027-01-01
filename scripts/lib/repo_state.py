"""Whether GitHub has archived a repo, so no command or hook touches it, since an archived repo accepts no push and a commit made there can never leave the machine.
`archived(path)` asks GitHub once per repo and remembers the answer for a day in ~/.olivercode/repo-state.json; any failure to ask answers None and is not remembered, so the helper fails open and never blocks work on its own trouble."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    from lib import gh_budget, gitfiles, saved_state
    from lib.local_config import OC_ROOT, excluded_repos, load_local
except ImportError:  # run from scripts/lib itself, as the other shared-state modules are
    import gh_budget  # type: ignore[no-redef]
    import gitfiles  # type: ignore[no-redef]
    import saved_state  # type: ignore[no-redef]
    from local_config import OC_ROOT, excluded_repos, load_local  # type: ignore[no-redef]

TTL_SECONDS = 24 * 3600
OFF_ENV = "OLIVERCODE_ARCHIVED"  # "off" skips every lookup; the test harness sets it so no test reaches GitHub
FILE = "repo-state.json"
GITHUB_ORIGIN = re.compile(r"github\.com[:/]([^/:\s]+)/([^/\s]+?)(?:\.git)?/?$")
ANY_ORIGIN = re.compile(r"[:/]([^/:\s]+)/([^/\s]+?)(?:\.git)?/?$")  # a host alias or a local path, as a fleet clone may have
_said: set[str] = set()
SKIP_DIRS = {"node_modules", ".git", "Library", ".Trash", ".venv", "venv", "__pycache__", ".next", "dist", "build"}
MAX_DEPTH = 3
WORKTREES = "_worktrees.noindex"


def story_worktree(repo: str = "[^/]+") -> re.Pattern:
    """The pattern of a story worktree's folder, `/_worktrees(.noindex)/REPO-N`, in a path or command line; group 1 is N, and REPO is regex text. The layout is written only here."""
    return re.compile(rf"/{re.escape(WORKTREES.removesuffix('.noindex'))}(?:\.noindex)?/{repo}-(\d+)(?![^/\s])")


def _gh(args: list[str]) -> tuple[int, str]:
    done = gh_budget.run(args, timeout=3)
    return done.returncode, done.stdout


def origin(repo_path: Path | str, *, timeout: float = 1.5, any_host: bool = False) -> str | None:
    """`owner/name` of the checkout's GitHub origin, or of any origin with `any_host`, else None."""
    found = (ANY_ORIGIN if any_host else GITHUB_ORIGIN).search(gitfiles.out(Path(repo_path), "remote", "get-url", "origin", timeout=timeout).strip())
    return f"{found.group(1)}/{found.group(2)}" if found else None


def _cache() -> dict:
    return saved_state.read(saved_state.path(FILE))


def _remember(slug: str, state: str, now: float) -> None:
    try:
        entries = _cache()
        entries[slug] = {"state": state, "at": now}
        saved_state.write(saved_state.path(FILE), entries)
    except OSError:
        pass  # an unwritable cache only costs the next call another lookup


def archived(repo_path: Path | str, runner=None, clock=time.time) -> str | None:
    """"archived" when GitHub says so, else None. `runner(args)` returns (code, stdout)."""
    return read_archived(repo_path, runner, clock)[0]


def read_archived(repo_path: Path | str, runner=None, clock=time.time) -> tuple[str | None, bool]:
    """(state, unread): state as `archived` answers, and unread True only when the question could not be answered this call (GitHub held, offline or the repo unresolvable).
    A caller that must not guess at an unread repo's state (`olivercode repos`) can then tell that apart from a confirmed active one."""
    if os.environ.get(OFF_ENV, "").lower() == "off":
        return None, False
    slug = origin(repo_path)
    if not slug:
        return None, False
    now = clock()
    hit = _cache().get(slug)
    if isinstance(hit, dict) and hit.get("state") in ("active", "archived") and now - float(hit.get("at", 0)) < TTL_SECONDS:
        return (None if hit.get("state") == "active" else hit.get("state")), False
    try:
        code, out = (runner or _gh)(["repo", "view", slug, "--json", "isArchived"])
    except (OSError, subprocess.SubprocessError):
        return None, True
    if code != 0:
        # "Could not resolve to a repository" is also what GitHub says for the wrong account or no access, so it is
        # not proof of deletion. It answers None and is never cached, so it cannot block every commit for a day (#691).
        return None, True
    try:
        flag = json.loads(out)["isArchived"]
    except (ValueError, KeyError, TypeError):
        return None, True
    state = "archived" if flag is True else "active"
    _remember(slug, state, now)
    return (None if state == "active" else state), False


def skip_line(name: str, state: str) -> str:
    """The one line printed for a repo GitHub reports archived, shared by every caller that reports it."""
    return f"  skip {name}: {state} on GitHub"


def skipped(name: str, repo_path: Path | str) -> bool:
    """True when the repo is archived; says so once per repo per process, on stdout."""
    state = archived(repo_path)
    if not state:
        return False
    if str(repo_path) not in _said:
        _said.add(str(repo_path))
        print(skip_line(name, state))
    return True


def main_checkout_lag(root: Path, fetch: bool = False, branch: str = "main") -> tuple[int, str]:
    """(commits the checkout trails origin/BRANCH by, its state): 'clean' when it is on BRANCH with no edits and no local commits, so
    a fast-forward is safe, else 'edited', 'diverged' or 'off main' (off BRANCH, the literal callers compare). Fetches first when asked."""
    if fetch:
        gitfiles.run(root, "fetch", "-q", "origin", timeout=60)
    behind = gitfiles.run(root, "rev-list", "--count", f"HEAD..origin/{branch}", timeout=60)
    if behind.returncode:
        return 0, "unknown"
    if gitfiles.run(root, "rev-parse", "--abbrev-ref", "HEAD", timeout=60).stdout.strip() != branch:
        state = "off main"
    elif gitfiles.run(root, "status", "--porcelain", "--untracked-files=no", timeout=60).stdout.strip():
        state = "edited"
    elif gitfiles.run(root, "rev-list", "--count", f"origin/{branch}..HEAD", timeout=60).stdout.strip() != "0":
        state = "diverged"
    else:
        state = "clean"
    return int(behind.stdout.strip() or 0), state


@dataclass
class Problem:
    step: str
    text: str
    fixable: bool = False
    fixed: bool = False
    removed: str = ""  # what the step ended or removed, also when that fixed only part of the problem
    unread: bool = False  # the step could not read what it judges, so no owner line of it is closed
    level: str = "FAIL"  # health: FAIL, WARN, OK, INFO or EXCEPTION. The text is the cause, with no repo name in it
    repo: str = ""  # health: the repo the cause is found in
    path: str = ""  # health: that repo's folder, which `fix` names
    fix: str = ""  # health: what to run


def repos(root: Path) -> list[Path]:
    """Every repo directly under `root`: not a reserved `_...` folder, holding a `.git` folder."""
    if not root.is_dir():
        return []
    return [p for p in sorted(root.iterdir())
            if not p.name.startswith("_") and (p / ".git").is_dir()]


def fleet_repos(root: Path) -> list[Path]:
    """The repos under `root` and the protected ones whose .git symlink broke, leaving only their nosync folder, without an archived repo or one the owner excluded with `olivercode repos`.
    An excluded one is dropped with no GitHub call and no line printed, since the owner already answered (#3315)."""
    from lib import hygiene  # late: run as a script, this file has no `lib` package for hygiene to import gitfiles from
    found = repos(root)
    if root.is_dir():
        have = {p.resolve() for p in found}
        found += [p for p in sorted(root.iterdir()) if p.resolve() not in have
                  and not p.name.startswith("_") and (p / hygiene.NOSYNC).is_dir()]
    excluded = set(excluded_repos())
    return [p for p in found if p.name not in excluded and not skipped(p.name, p)]


def checkouts(base: Path):
    """Yield every folder under base (to MAX_DEPTH) that holds a `.git`, without descending into one."""
    if not base.is_dir():
        return
    base_depth = len(base.parts)
    for here, dirs, _ in os.walk(base):
        here_path = Path(here)
        if (here_path / ".git").exists():
            dirs[:] = []
            yield here_path
            continue
        if len(here_path.parts) - base_depth >= MAX_DEPTH:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (here_path / d).is_symlink()]


def repos_under_root(root: Path, oc_root: Path) -> list[Path]:
    """Every checkout under repoRoot (ROOT) except OliverCode, leaving out `_worktrees.noindex`, `_archive` and every other `_` folder."""
    return sorted(path for path in checkouts(root)
                  if path.resolve() != oc_root.resolve() and not any(part.startswith("_") for part in path.relative_to(root).parts))


def wanted(root: Path, entry: dict) -> bool:
    """False when the manifest entry has a `requires` list and the repo holds none of its paths, so the file would read nothing there."""
    return not entry.get("requires") or any((root / rel).exists() for rel in entry["requires"])


def repo_visibility(slug: tuple[str, str] | None) -> tuple[str, str]:
    """The repo's GitHub visibility as ("public" | "private", reason). Anything unreadable is public, the stricter variant, which runs the PII gate."""
    if not slug:
        return "public", "the repo has no origin remote"
    done = gh_budget.run(["api", f"repos/{slug[0]}/{slug[1]}", "--jq", ".visibility"])
    if done.returncode == 0 and done.stdout.strip():
        return ("public" if done.stdout.strip() == "public" else "private"), ""
    return "public", "gh could not read the repo's visibility"


if __name__ == "__main__":
    # `repo_state.py [DIR]` prints the state of one checkout, for a quick look.
    print(archived(sys.argv[1] if len(sys.argv) > 1 else ".") or "active")


@dataclass
class Config:
    root: Path
    worktrees: Path
    archive: Path
    watch: list
    allow: list
    work: Path | None = None  # the one folder for files that are not repos: workRoot, default _work inside the repo root
    scan_outside: list = field(default_factory=list)  # the only folders outside the repo root that placement reads: scanOutside

    def __post_init__(self):
        self.work = self.work or self.root / "_work"


def _p(value: str) -> Path:
    return Path(value).expanduser()


def config() -> Config:
    local = load_local()
    root = _p(local["repoRoot"]) if local.get("repoRoot") else OC_ROOT.parent
    watch = [_p(w) for w in local.get("watchRoots") or []]
    return Config(root=root, worktrees=root / WORKTREES, archive=root / "_archive",
                  watch=watch, allow=[_p(a) for a in local.get("allowOutside", [])],
                  scan_outside=[_p(a) for a in local.get("scanOutside", [])],
                  work=_p(local["workRoot"]) if local.get("workRoot") else None)


def main_checkout(path: Path, own: bool = False) -> Path | None:
    """The main checkout of the repo `path` belongs to, or None when `path` is that checkout (unless `own`) or is not in a git repo (#1575)."""
    common = gitfiles.run(path, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=30)
    if common.returncode or not common.stdout.strip():
        return None
    main = Path(common.stdout.strip()).resolve().parent
    return None if (main == path.resolve() and not own) or not main.is_dir() else main
