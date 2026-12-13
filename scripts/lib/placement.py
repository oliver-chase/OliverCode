"""One home for repos: every checkout, worktree and backup lives under repoRoot.

`olivercode.local.json` names the root (`repoRoot`, default the folder that holds OliverCode),
the folders to scan for strays (`watchRoots`, default ~/Developer, ~/Desktop and ~/Documents)
and the checkouts allowed to stay elsewhere (`allowOutside`). Worktrees live in
`<repoRoot>/_worktrees.noindex` and backups in `<repoRoot>/_archive`.
Older worktrees in `<repoRoot>/_worktrees` stay found until maintain moves them.

`health`, `place` and the session-start hook read findings from here, placement_gate.py holds
what `placement_guard.py` refuses, and `clean` removes what is reclaimable.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from lib import gh_budget, open_issues, outsiders, repo_gates  # noqa: F401
from lib.local_config import OC_ROOT, claude_dir, load_local, other_device
from lib import failure_log, gitfiles, repo_state

FRESH_HOURS = 2

SKIP_DIRS = {"node_modules", ".git", "Library", ".Trash", ".venv", "venv", "__pycache__", ".next", "dist", "build"}
STORY_BRANCH = re.compile(r"story/(\d+)")
CLOSED_BRANCH = re.compile(r"(?:story/|backup/(?:.*\D-)?)(\d+)")  # a story's, never a date's
BACKUP_NAME = re.compile(r"(backup|\.bak$|-old$|-copy$)", re.IGNORECASE)
MAX_DEPTH = 3
WORKTREES = "_worktrees.noindex"
LEGACY_WORKTREES = "_worktrees"


@dataclass
class Config:
    root: Path
    worktrees: Path
    archive: Path
    watch: list
    allow: list


@dataclass
class Finding:
    kind: str  # repo, worktree, backup, broken-link, other-device, worktree-hooks
    path: Path
    fix: str


def _p(value: str) -> Path:
    return Path(value).expanduser()


def config() -> Config:
    local = load_local()
    root = _p(local["repoRoot"]) if local.get("repoRoot") else OC_ROOT.parent
    home = Path.home()
    watch = [_p(w) for w in local["watchRoots"]] if local.get("watchRoots") is not None else [home / "Developer", home / "Desktop", home / "Documents"]
    return Config(root=root, worktrees=root / WORKTREES, archive=root / "_archive",
                  watch=watch, allow=[_p(a) for a in local.get("allowOutside", [])])


def worktree_folders(cfg: Config) -> list[Path]:
    """The worktrees folder and the older _worktrees one, whose worktrees maintain moves."""
    return [cfg.worktrees, cfg.root / LEGACY_WORKTREES]


def work_dir() -> Path:
    """The one home for scratch, output and backup files a session makes; maintain clears what sits unchanged for 7 days."""
    return Path.home() / ".olivercode" / "work"


def inside(path: Path, parent: Path) -> bool:
    return path.resolve().is_relative_to(parent.resolve())


# Folders a sync service mirrors and can evict when the disk fills, which takes a repo's working files away.
SYNCED_PLACES = ("Documents", "Desktop", "Library/Mobile Documents", "Library/CloudStorage", "Dropbox", "OneDrive", "Google Drive")
FILE_PROVIDER_XATTR = "com.apple.file-provider-domain-id"
SAFE_ROOT = "~/Developer/Repos"  # the suggested default for the fix text; the owner's own repoRoot is what counts
# Ignored files a worktree may hold that exist nowhere else: environment files, secrets and local settings.
LOCAL_ONLY = re.compile(r"(^|/)(\.env[^/]*|\.secrets/|[^/]*\.local(\.[^/]*)?)$|(^|/)\.secrets/")


def has_file_provider_xattr(path: Path) -> bool:
    """True when macOS marks the folder as managed by a File Provider (iCloud Drive, Dropbox, OneDrive, Google Drive)."""
    try:
        ran = subprocess.run(["xattr", str(path)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return FILE_PROVIDER_XATTR in ran.stdout


def synced_place(path: Path, home: Path | None = None) -> str:
    """The synced folder that holds path, or "" when none: a known synced place under home, or a File Provider folder."""
    home = home or Path.home()
    real = Path(path).expanduser().resolve()
    for place in SYNCED_PLACES:
        if inside(real, home / place):
            return f"~/{place}"
    for folder in (real, *real.parents):
        if folder == Path(folder.anchor):
            break
        if has_file_provider_xattr(folder):
            return str(folder)
    return ""


def main_checkout(path: Path) -> Path | None:
    """The main checkout of the repo `path` belongs to, or None when `path` is that checkout or is not in a git repo (#1575)."""
    common = gitfiles.run(path, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=30)
    if common.returncode or not common.stdout.strip():
        return None
    main = Path(common.stdout.strip()).resolve().parent
    return None if main == path.resolve() or not main.is_dir() else main


def is_worktree(path: Path) -> bool:
    """A linked worktree has a `.git` file that points into the owner's .git/worktrees."""
    git = path / ".git"
    if not git.is_file():
        return False
    try:
        return "/worktrees/" in git.read_text(errors="ignore")
    except OSError:
        return False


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


def repos(cfg: Config) -> list[Path]:
    """Every repo directly under cfg.root: not a reserved `_...` folder, holding a `.git` folder."""
    if not cfg.root.is_dir():
        return []
    return [p for p in sorted(cfg.root.iterdir())
            if not p.name.startswith("_") and (p / ".git").is_dir()]


def linked_worktrees(cfg: Config) -> list[tuple[Path, Path]]:
    """(worktree, owning repo) for every linked worktree git knows about, wherever it sits (including /tmp)."""
    found = []
    for repo in repos(cfg):
        for line in gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=30).stdout.splitlines():
            if line.startswith("worktree "):
                path = Path(line[9:])
                if path.name == ".git.nosync":  # git names the main checkout after a protected repo's git folder
                    path = path.parent
                if path.resolve() != repo.resolve():
                    found.append((path, repo))
    return found


def belongs_to_other_device(name: str, slug: str | None) -> bool:
    """True when a repo's folder or clone name is listed in otherDeviceRepos, or its GitHub owner in otherDeviceOwners."""
    repos, owners = other_device()
    return name.lower() in repos or bool(slug and slug.split("/")[0].lower() in owners)


def findings(cfg: Config | None = None) -> list[Finding]:
    """Everything out of place: repos and worktrees outside the root, worktrees outside the worktree folders, backups and broken links."""
    cfg = cfg or config()
    out: list[Finding] = []
    seen: set[Path] = set()
    for base in cfg.watch:
        for repo in checkouts(base):
            real = repo.resolve()
            if real in seen or inside(repo, cfg.root) or any(inside(repo, a) for a in cfg.allow):
                continue
            seen.add(real)
            if is_worktree(repo):
                out.append(Finding("worktree", repo, f"move it to {cfg.worktrees}/{repo.name}"))
            else:
                out.append(Finding("repo", repo, f"move it to {cfg.root}/{repo.name}"))
    if cfg.root.is_dir():
        for child in sorted(cfg.root.iterdir()):
            if child.name.startswith("_"):
                continue
            if child.is_symlink() and not child.exists():
                out.append(Finding("broken-link", child, "remove the dead link"))
            elif child.is_symlink():
                out.append(Finding("repo", child, f"replace the link with the real folder {child.resolve()}"))
            elif is_worktree(child):
                out.append(Finding("worktree", child, f"move it to {cfg.worktrees}/{child.name}"))
            elif (child / ".git").exists() and belongs_to_other_device(child.name, repo_state.origin(child, timeout=30)):
                out.append(Finding("other-device", child, "it belongs to another device: move it out of the repo root or remove it"))
            elif BACKUP_NAME.search(child.name):
                out.append(Finding("backup", child, f"move it to {cfg.archive}/{child.name}"))
    for path, repo in linked_worktrees(cfg):
        if path.resolve().parent == (repo / ".claude" / "worktrees").resolve():
            continue  # Claude Code puts a subagent's isolated worktree here and removes it when the agent ends
        if path.resolve() not in seen and not any(inside(path, f) for f in worktree_folders(cfg)) and not any(f.path == path for f in out):
            out.append(Finding("worktree", path, f"move it with `git -C {repo} worktree move {path} {cfg.worktrees}/{path.name}`"))
    for folder in dict.fromkeys(f for f in worktree_folders(cfg) if f.is_dir()):
        for child in sorted(folder.iterdir()):
            if child.name.startswith("."):
                continue
            if not is_worktree(child):
                out.append(Finding("repo", child, f"only linked worktrees belong in {folder.name}"))
            elif repo_gates.has_gates(child) and repo_gates.gate_problem(child):
                out.append(Finding("worktree-hooks", child, f"run `{repo_gates.fix_command(child)}`, so its first commit is not refused ({repo_gates.gate_problem(child)})"))
    return out


@dataclass
class Worktree:
    path: Path
    branch: str
    dirty: bool
    merged: bool
    common: Path


def _status(path: Path) -> list[str] | None:
    """The lines of `git status --short --ignored`, or None when git cannot say."""
    status = gitfiles.run(path, "status", "--short", "--ignored", timeout=30)
    return None if status.returncode else [line for line in status.stdout.splitlines() if line.strip()]


def uncommitted(path: Path) -> bool | None:
    """True when the checkout holds a change, an untracked file or an ignored file with local secrets or settings, which removing a worktree would
    delete. None when git cannot say."""
    lines = _status(path)
    return None if lines is None else any(not line.startswith("!!") or LOCAL_ONLY.search(line[3:]) for line in lines)


def _holds_local_files(path: Path) -> bool:
    """True when an ignored env, secrets or local-settings file is in `path`, or git cannot say. No patch carries those, so removing the worktree would lose them."""
    lines = _status(path)
    return lines is None or any(line.startswith("!!") and LOCAL_ONLY.search(line[3:]) for line in lines)


def landing_sha(repo: Path, ref: str, n: str | int, *since: str) -> str:
    """The sha of the newest commit on `ref` that names story n as (#n), or ''. A story lands as a squashed commit, so this is the proof it landed,
    which the drain's close and `worktrees` share. `since` holds extra git log filters."""
    ran = gitfiles.run(repo, "log", ref, "-n", "400", *since, "--format=%H%x09%s", timeout=60)
    return next((line.split("\t")[0] for line in ran.stdout.splitlines() if f"(#{n})" in line), "") if ran.returncode == 0 else ""


def remove_checkout(path: Path) -> str:
    """The one removal of a worktree, as one line: `REMOVE path`, `KEEP   path (why)` or `FAILED path: why`.
    It stays when OliverCode runs from it or an ignored env, secrets or local file is there, which no patch holds. Its tracked and untracked changes are
    saved as one patch under ~/.olivercode/rescued, named for its story, and it is removed only once the patch is written. The patch is git's bytes,
    binary files included, so `git apply` restores them exactly. Whether its commits are landed or a builder is using it stays with the caller."""
    if runs_olivercode(path):
        return f"KEEP   {path} (OliverCode runs from it)"
    common = gitfiles.run(path, "rev-parse", "--git-common-dir", timeout=30)
    if common.returncode or _holds_local_files(path):
        return f"KEEP   {path} (it holds an ignored env, secrets or local file, or git cannot read it)"
    added = gitfiles.run(path, "add", "-A", "-N", timeout=60)  # a new file's presence only, so the diff below carries its content too
    diff = gitfiles.run(path, "diff", "HEAD", "--binary", "--no-textconv", "--no-ext-diff", timeout=60, text=False)
    unsaved = f"FAILED {path}: the patch could not be saved, so nothing was removed"
    if added.returncode or diff.returncode:
        return unsaved
    if diff.stdout.strip():
        branch = gitfiles.run(path, "branch", "--show-current", timeout=30).stdout.strip()
        story = CLOSED_BRANCH.fullmatch(branch) if branch else None
        name = f"story-{story.group(1)}" if story else re.sub(r"[^\w.-]", "-", branch or path.name)
        rescued = failure_log.home() / "rescued"
        rescued.mkdir(parents=True, exist_ok=True)
        try:
            (rescued / f"{name}-{time.time_ns()}.patch").write_bytes(diff.stdout)
        except OSError:
            return unsaved
    owner = (path / common.stdout.strip()).resolve().parent
    gone = gitfiles.run(owner, "worktree", "remove", "--force", str(path), timeout=30)  # its changes are saved above, so force past them
    return f"REMOVE {path}" if gone.returncode == 0 else f"FAILED {path}: {gone.stderr.strip()[:80]}"


def save_and_remove(path: Path) -> bool:
    """True when `remove_checkout` removed `path`; the step `sweep`, `clean` and `remove_landed` share."""
    return remove_checkout(path).startswith("REMOVE")


def remove_landed(path: Path) -> bool:
    """Remove a worktree whose story just landed unless it holds a change or OliverCode runs from it. git keeps one that changed since."""
    return uncommitted(path) is False and remove_checkout(path).startswith("REMOVE")


def remove_branch(repo: Path, name: str, where: str) -> str:
    """The one removal of a branch, `where` "local" or "origin", as one line like `remove_checkout`'s. It stays when git cannot list the worktrees,
    the name is the default, `main`, `master`, `develop` or the engineBranch, a worktree has it checked out, the default branch lacks a commit of it,
    or, on origin, a pull request is open or GitHub cannot say. The origin delete carries a lease on the sha just read, so a branch that moved stays."""
    from lib import local_config  # local import: local_config imports modules that import this one
    default = _default_ref(repo)
    ref = f"origin/{name}" if where == "origin" else name
    listing = gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=30)
    if listing.returncode:
        why = "git cannot list its worktrees"
    elif name in PROTECTED_REMOTE_BRANCHES | {local_config.setting("engineBranch"), default.removeprefix("origin/")}:
        why = "it is a protected branch"
    elif name in checked_out(listing.stdout):
        why = "a worktree has it checked out"
    elif not held_by_default(repo, ref, default):
        why = f"it holds commits that are not on {default}"
    elif where == "origin" and _open_pr(repo, name):
        why = "an open pull request holds it, or GitHub cannot say"
    else:
        sha = gitfiles.run(repo, "rev-parse", "--verify", "--quiet", ref, timeout=30).stdout.strip()
        args = ("push", f"--force-with-lease=refs/heads/{name}:{sha}", "origin", "--delete", name) if where == "origin" else ("branch", "-D", name)
        gone = gitfiles.run(repo, *args, timeout=30)
        return f"REMOVE {where} branch {name}" if gone.returncode == 0 else f"FAILED {where} branch {name}: {gone.stderr.strip()[:80]}"
    return f"KEEP   {where} branch {name} ({why})"


_reading: list[list[Worktree] | None] = []  # the list read once inside one_reading, for every step that needs it


@contextlib.contextmanager
def one_reading():
    """Inside it the first `worktrees` call reads the list and each later call, whatever its config, returns that same list."""
    _reading.append(None)
    try:
        yield
    finally:
        _reading.pop()


def _forget(path: Path) -> None:
    """Drop a removed worktree from the shared list a reading caller holds, so a later call inside the same `one_reading` sees it gone."""
    if _reading and _reading[-1] is not None:
        _reading[-1] = [w for w in _reading[-1] if w.path.resolve() != path.resolve()]


def worktrees(cfg: Config | None = None) -> list[Worktree]:
    """Every linked worktree git knows of in the root's repos or found in the watched folders, with its merge and dirty state."""
    if _reading and _reading[-1] is not None:
        return _reading[-1]
    found = _read_worktrees(cfg or config())
    if _reading:
        _reading[-1] = found
    return found


def _read_worktrees(cfg: Config) -> list[Worktree]:
    found = []
    seen: set[Path] = set()
    candidates = [path for path, _ in linked_worktrees(cfg)]
    for base in cfg.watch:
        candidates += [r for r in checkouts(base) if is_worktree(r)]
    for repo in candidates:
        if repo.resolve() in seen or not repo.is_dir():
            continue
        seen.add(repo.resolve())
        dirty = uncommitted(repo)
        default = _default_ref(repo)  # the engineBranch for an OliverCode checkout, else origin's HEAD
        merged = gitfiles.run(repo, "merge-base", "--is-ancestor", "HEAD", default, timeout=30).returncode == 0
        common = gitfiles.run(repo, "rev-parse", "--git-common-dir", timeout=30)
        branch = gitfiles.run(repo, "branch", "--show-current", timeout=30)
        story = STORY_BRANCH.fullmatch(branch.stdout.strip())
        merged = merged or bool(story and landing_sha(repo, default, story.group(1)))  # a landed story is a new squashed commit, never an ancestor
        if not merged:  # landed under another name or branch: every file it touched since the merge base already matches default
            fork = gitfiles.run(repo, "merge-base", "HEAD", default, timeout=30).stdout.strip()
            touched = gitfiles.run(repo, "diff", "--name-only", fork, "HEAD", timeout=30).stdout.split() if fork else []
            merged = bool(touched) and gitfiles.run(repo, "diff", "--quiet", default, "HEAD", "--", *touched, timeout=30).returncode == 0
        if dirty is None or common.returncode or branch.returncode:
            continue  # an unread status or branch looks clean and unclaimed, so `clean` would remove the worktree
        found.append(Worktree(repo, branch.stdout.strip(), dirty, merged, Path(common.stdout.strip()).resolve().parent))
    return found


def _story_of(wt: Worktree) -> str:
    """The story a worktree's unlanded work belongs to: the number in its last commit subject or its branch name."""
    subject = gitfiles.run(wt.path, "log", "-1", "--format=%s", timeout=30).stdout
    found = re.search(r"\(#(\d+)\)", subject) or re.search(r"(\d+)", wt.branch or "")
    return f"story #{found.group(1)}" if found else "its story"


def held_reason(wt: Worktree) -> str:
    """Why a merged and clean worktree stays anyway: a live dispatch claim holds its story, or a builder used it in the last
    FRESH_HOURS. Empty when nothing holds it."""
    story = STORY_BRANCH.fullmatch(wt.branch or "")
    if story and _claimed(story.group(1)):
        return f"a dispatch claim holds story #{story.group(1)}"
    found = gitfiles.run(wt.path, "rev-parse", "--git-dir", timeout=30)
    stamps = []
    index = wt.path / found.stdout.strip() / "index"  # any git command a builder runs rewrites it
    for path in () if found.returncode else (wt.path, wt.path / ".git", index):
        with contextlib.suppress(OSError):
            stamps.append(path.stat().st_mtime)
    if not stamps:
        return "its folder cannot be read"
    if time.time() - max(stamps) < FRESH_HOURS * 3600:
        return f"used in the last {FRESH_HOURS} hours, so a builder may still be working in it"
    return ""


def _claimed(number: str) -> bool:
    """True while a dispatch claim on this story number is younger than CLAIM_HOURS, in any repo. The claims are written by cmd_dispatch."""
    from log_action import CLAIM_HOURS  # noqa: PLC0415 -- log_action reaches this module at import, so a top import is circular
    now = time.time()
    return any(key.endswith(f"#{number}") and isinstance(v, dict) and now - float(v.get("at", 0)) < CLAIM_HOURS * 3600 for key, v in gh_budget.read_claims().items())


def runs_olivercode(path: Path) -> bool:
    """True when PATH holds the running code or the target of the installed CLAUDE.md link, so removing it breaks the install."""
    return inside(OC_ROOT, path) or inside(claude_dir() / "CLAUDE.md", path)


def sweeps(wt: Worktree, swept: set[Path]) -> bool:
    """True for a story's worktree in a repo of `swept`: `sweep` alone removes and reports it."""
    return bool(CLOSED_BRANCH.fullmatch(wt.branch or "")) and wt.common in swept


def clean(cfg: Config | None = None, apply: bool = False) -> list[str]:
    """What happens to each worktree `sweeps` leaves and why, then the merged origin branches."""
    from lib import maintain
    cfg = cfg or config()
    swept, lines = maintain.swept_repos(cfg), []
    for wt in list(worktrees(cfg)):
        if sweeps(wt, swept):
            continue
        if runs_olivercode(wt.path):
            lines.append(f"KEEP   {wt.path} (OliverCode runs from it)")
        elif wt.dirty:
            lines.append(f"KEEP   {wt.path} (uncommitted changes)")
        elif not wt.merged:
            lines.append(f"KEEP   {wt.path} (finish or discard {_story_of(wt)}: branch {wt.branch or 'detached'} has commits not on {_default_ref(wt.path)})")
        elif held := held_reason(wt):
            lines.append(f"KEEP   {wt.path} ({held})")
        elif apply:
            done = save_and_remove(wt.path)
            lines.append(f"REMOVE {wt.path}" if done else f"FAILED {wt.path}: the patch could not be saved, so nothing was removed")
            if done:
                _forget(wt.path)
        else:
            lines.append(f"REMOVE {wt.path} (merged and clean; run with --apply)")
    return lines + remote_branches(cfg, apply=apply)


def checked_out(listing: str) -> set[str]:  # branches `git worktree list --porcelain` shows: a session may be live, so never touched
    return {l[len("branch refs/heads/"):] for l in listing.splitlines() if l.startswith("branch refs/heads/")}


def sweep(repo: Path, apply: bool = True, done: int = 0) -> list[str]:
    """Bundle and remove closed stories' worktrees and branches, `done` the just closed one's."""
    slug = repo_state.origin(repo, timeout=30)
    if not slug:
        return []
    if apply and gitfiles.run(repo, "fetch", "--prune", "--quiet", "origin", timeout=60).returncode:
        return [f"FAILED {repo.name}: origin was not fetched, so nothing was removed"]
    main = main_checkout(repo) or repo.resolve()
    found, trees = {}, {}
    heads = ("for-each-ref", "--format=%(refname)%09%(worktreepath)", "refs/heads", "refs/remotes")
    for row in gitfiles.out(repo, *heads, timeout=30).splitlines():
        ref, _, tree = row.partition("\t")
        branch = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/")
        if CLOSED_BRANCH.fullmatch(branch):
            found.setdefault(branch, []).append(ref)
            trees.update({branch: Path(tree)} if tree else {})
    if not found:
        return []
    rows = open_issues.fetch(slug)
    still_open = None if rows is None else {r["number"] for r in rows}
    lines, gone = [], []
    for branch, refs in found.items():
        n, path, why = int(CLOSED_BRANCH.fullmatch(branch)[1]), trees.get(branch), ""
        if not (n == done or still_open is not None and n not in still_open):
            if done:
                continue
            why = f"branch {branch} goes only once its story closes"
        elif _claimed(str(n)):
            why = f"a dispatch claim holds story #{n}"
        elif path:
            if path == main or (dirty := uncommitted(path)) is None:
                continue
            if runs_olivercode(path):
                why = "OliverCode runs from it"
            elif dirty:
                if not apply:
                    why = f"story #{n} is closed, with uncommitted changes"
                elif save_and_remove(path):
                    _forget(path)
                    path = None  # already saved as a rescued patch and removed; the branch below still goes
                else:
                    lines.append(f"FAILED {path}: story #{n} is closed, but its uncommitted changes could not be saved")
                    continue
            elif n != done:
                why = held_reason(Worktree(path, branch, False, False, main))
        if not why and f"refs/remotes/origin/{branch}" in refs and _open_pr(repo, branch):
            why = f"an open pull request holds branch {branch}"
        if not why:
            gone.append((n, branch, refs, path))
        elif path and path != main:
            lines.append(f"KEEP   {path} ({why})")
    if apply:
        return lines + (_remove_closed(main, slug, gone) if gone else [])
    return lines + [f"REMOVE {main.name}: branch {branch} (story #{n} is closed; run with --apply)"
                    for n, branch, _, _ in gone]


def _remove_closed(main: Path, slug: str, gone: list[tuple]) -> list[str]:
    """Bundle the refs of `gone`, `sweep`'s rows, then remove them. No bundle, no removal."""
    from log_action import gh_api, write_refusal  # noqa: PLC0415 -- it reaches this module
    bundle = failure_log.home() / "backups" / f"{main.name}-{time.time_ns()}.bundle"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    every = (ref for row in gone for ref in row[2])
    saved = gitfiles.run(main, "bundle", "create", str(bundle), *every, timeout=600)
    if saved.returncode:
        return [f"FAILED {main.name}: no bundle, nothing was removed: {saved.stderr.strip()[:80]}"]
    lines, told = [], {}
    for n, branch, refs, path in gone:
        steps = [(f"worktree {path}", ("worktree", "remove", str(path)))] if path else []
        if f"refs/heads/{branch}" in refs:  # -D: a squashed land never makes it an ancestor
            steps.append((f"local branch {branch}", ("branch", "-D", branch)))
        if (remote := f"refs/remotes/origin/{branch}") in refs:  # leased: a moved branch stays
            sha = gitfiles.out(main, "rev-parse", remote, timeout=30).strip()
            lease = f"--force-with-lease=refs/heads/{branch}:{sha}"
            steps.append((f"origin branch {branch}", ("push", lease, "origin", "--delete", branch)))
        for what, args in steps:
            ran = gitfiles.run(main, *args, timeout=60)
            if ran.returncode:
                lines.append(f"FAILED {main.name}: {what}: {ran.stderr.strip()[:80]}")
                break
            lines.append(f"REMOVE {main.name}: {what}")
            told.setdefault(n, []).append(what)
        if path and not path.exists():
            _forget(path)
    refused = write_refusal(slug, main) if told else ""
    for n, removed in told.items():
        text = (f"OliverCode removed {', '.join(removed)} for this closed story. "
                f"The refs are saved in {bundle}.").replace(str(Path.home()), "~")  # no home path
        post = [f"repos/{slug}/issues/{n}/comments", "-f", f"body={text}"]
        if refused or gh_api(post).returncode:
            lines.append(f"FAILED {main.name}: no comment on story #{n}; bundle {bundle}")
    return lines


PROTECTED_REMOTE_BRANCHES = {"main", "master", "develop"}


def _default_ref(repo: Path) -> str:
    """The default branch as a remote-tracking ref: origin's HEAD when it names one, else origin/main."""
    from lib import agent_loop  # local import: agent_loop imports modules that import this one
    return f"origin/{agent_loop.default_branch(repo)}"


def _open_pr(repo: Path, name: str) -> bool:
    """True when an open pull request has this branch as its head, or when GitHub cannot say, so the branch stays. The REST call
    spends no GraphQL points, and a hit per-minute call cap counts as cannot say."""
    slug = repo_state.origin(repo, timeout=30)
    if not slug or gh_budget.reserve_call():  # reserve_call counts a call, so test slug first; it returns '' when the call may go ahead
        return True
    head = quote(f"{slug.split('/')[0]}:{name}")
    try:
        done = subprocess.run(["gh", "api", f"repos/{slug}/pulls?state=open&head={head}", "--jq", "length"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    count = done.stdout.strip()
    return done.returncode != 0 or not count.isdigit() or int(count) > 0


def held_by_default(repo: Path, ref: str, default: str) -> bool:
    """True when `default` holds every commit of `ref` or an equal change by patch id (git cherry), so deleting it loses nothing."""
    done = gitfiles.run(repo, "cherry", default, ref, timeout=60)
    return done.returncode == 0 and not any(line.startswith("+") for line in done.stdout.splitlines())


def prunable_remote(repo: Path, name: str) -> bool:
    """True when clean --apply may delete this origin branch: story/* or refresh-*, not protected or the engineBranch, with no open pull request."""
    from lib import local_config  # local import: local_config imports modules that import this one
    return (name.startswith(("story/", "refresh-")) and name not in PROTECTED_REMOTE_BRANCHES | {local_config.setting("engineBranch")}
            and not _open_pr(repo, name))


def remote_branches(cfg: Config | None = None, apply: bool = False) -> list[str]:
    """One line per origin branch prunable_remote allows whose changes its repo's default branch holds (held_by_default). With apply it is
    deleted on origin. Any other branch is someone's own and is never listed, and a branch a worktree has checked out is never touched."""
    cfg = cfg or config()
    lines = []
    for repo in repos(cfg):
        if apply and gitfiles.run(repo, "fetch", "--prune", "--quiet", "origin", timeout=30).returncode != 0:
            lines.append(f"FAILED {repo.name}: could not fetch origin, so no remote branch was checked")
            continue
        default = _default_ref(repo)
        listing = gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=30)
        if listing.returncode:
            lines.append(f"FAILED {repo.name}: could not list its worktrees, so no remote branch was checked")
            continue
        busy = checked_out(listing.stdout)
        for ref in sorted(gitfiles.run(repo, "branch", "-r", "--format=%(refname:short)", timeout=30).stdout.split()):
            name = ref.removeprefix("origin/")
            if ref == default or name in busy or not held_by_default(repo, ref, default) or not prunable_remote(repo, name):  # git before GitHub
                continue
            if not apply:
                lines.append(f"REMOVE {repo.name}: {ref} (changes already on {default}; run with --apply)")
                continue
            done = remove_branch(repo, name, "origin")  # the lease inside makes the push refuse if origin's branch moved since the merge check
            lines.append(f"REMOVE {repo.name}: {ref} (changes already on {default})" if done.startswith("REMOVE")
                         else f"FAILED {repo.name}: {ref} {done.partition(': ')[2] or done}")
    return lines

