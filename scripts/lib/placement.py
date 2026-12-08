"""One home for repos: every checkout, worktree and backup lives under repoRoot.

`olivercode.local.json` names the root (`repoRoot`, default the folder that holds OliverCode),
the folders to scan for strays (`watchRoots`, default ~/Developer, ~/Desktop and ~/Documents)
and the checkouts allowed to stay elsewhere (`allowOutside`). Worktrees live in
`<repoRoot>/_worktrees.noindex`, which Spotlight skips, and backups in `<repoRoot>/_archive`.
Older worktrees in `<repoRoot>/_worktrees` stay found until maintain moves them.

`health`, `place` and the session-start hook read findings from here, `placement_guard.py`
refuses a new clone or worktree outside the root, and `clean` removes what is reclaimable.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from lib import gh_budget, open_issues, repo_gates
from lib.local_config import OC_ROOT, claude_dir, load_local, other_device
from lib import gitfiles, repo_state

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))

FRESH_HOURS = 2

SKIP_DIRS = {"node_modules", ".git", "Library", ".Trash", ".venv", "venv", "__pycache__", ".next", "dist", "build"}
STORY_BRANCH = re.compile(r"story/(\d+)")
BACKUP_NAME = re.compile(r"(backup|\.bak$|-old$|-copy$)", re.IGNORECASE)
MAX_DEPTH = 3
WORKTREES = "_worktrees.noindex"  # Spotlight indexes no folder whose name ends in .noindex, so a run's writes cost it nothing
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


# A scratch name: out-*, scratch-*, tmp-*, *-copy or *-backup*. A word whose directory is a guarded folder and whose name fits is refused.
SCRATCH_NAME = re.compile(r"(out-.*|scratch-.*|tmp-.*|.*-copy|.*-backup.*)", re.IGNORECASE)
_WRITERS = {"touch", "tee", "cp", "mv", "mkdir"}


def scratch_violation(command_words: list[str], cwd: Path, cfg: Config | None = None, request: Callable[[], str] = lambda: "") -> str:
    """The refusal text when a command writes or redirects a scratch-named file into the session folder, ~/Documents or the worktrees folder, or ''.
    A name the owner's `request` (read only when a name fits) mentions is a deliverable and stays allowed."""
    cfg = cfg or config()
    words = list(command_words)
    targets = []
    for i, word in enumerate(words):
        if word.lstrip("0123456789&").startswith(">"):
            target = word.lstrip("0123456789&").lstrip(">") or (words[i + 1] if i + 1 < len(words) else "")
            targets.append(target)
    if words[:1] and Path(words[0]).name in _WRITERS:
        args = [w for w in words[1:] if not w.startswith("-") and not w.startswith(">")]
        targets += args[-1:] if Path(words[0]).name in ("cp", "mv") else args  # a cp or mv source is read, not written
    guarded = [cwd.resolve(), (Path.home() / "Documents").resolve(), cfg.worktrees.resolve()]
    for target in targets:
        dest = (cwd / _p(target)).resolve()
        if SCRATCH_NAME.fullmatch(dest.name) and dest.parent in guarded and dest.name not in request():
            return f"{dest.name} is a scratch file, so write it in {work_dir()}/ instead. See docs/RULES.md, File locations."
    return ""


def inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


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


def linked_worktrees(cfg: Config) -> list[tuple[Path, Path]]:
    """(worktree, owning repo) for every linked worktree git knows about, wherever it sits (including /tmp)."""
    found = []
    if not cfg.root.is_dir():
        return found
    for repo in sorted(cfg.root.iterdir()):
        if repo.name.startswith("_") or not (repo / ".git").is_dir():
            continue
        try:
            out = gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=30).stdout
        except OSError:
            continue
        for line in out.splitlines():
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


def uncommitted(path: Path) -> bool | None:
    """True when the checkout holds a change, an untracked file or an ignored file with local secrets or settings, which removing a worktree would
    delete. None when git cannot say."""
    status = gitfiles.run(path, "status", "--short", "--ignored", timeout=30)
    if status.returncode:
        return None
    return any(not line.startswith("!!") or LOCAL_ONLY.search(line[3:]) for line in status.stdout.splitlines() if line.strip())


def landing_sha(repo: Path, ref: str, n: str | int, *since: str) -> str:
    """The sha of the newest commit on `ref` that names story n as (#n), or ''. A story lands as a squashed commit, so this is the proof it landed,
    which the drain's close and `worktrees` share. `since` holds extra git log filters."""
    ran = gitfiles.run(repo, "log", ref, "-n", "400", *since, "--format=%H%x09%s", timeout=60)
    return next((line.split("\t")[0] for line in ran.stdout.splitlines() if f"(#{n})" in line), "") if ran.returncode == 0 else ""


def remove_landed(path: Path) -> bool:
    """Remove a worktree whose story just landed unless it holds a change or OliverCode runs from it. git keeps one that changed since."""
    common = gitfiles.run(path, "rev-parse", "--git-common-dir", timeout=30)
    if common.returncode or uncommitted(path) is not False or _runs_olivercode(path):
        return False
    owner = (path / common.stdout.strip()).resolve().parent
    return gitfiles.run(owner, "worktree", "remove", str(path), timeout=30).returncode == 0


_reading: list[list[Worktree] | None] = []  # the list read once inside one_reading, for every step that needs it


@contextlib.contextmanager
def one_reading():
    """Inside it the first `worktrees` call reads the list and each later call, whatever its config, returns that same list."""
    _reading.append(None)
    try:
        yield
    finally:
        _reading.pop()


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
        try:
            dirty = uncommitted(repo)
            default = _default_ref(repo)  # the engineBranch for an OliverCode checkout, else origin's HEAD
            merged = gitfiles.run(repo, "merge-base", "--is-ancestor", "HEAD", default, timeout=30).returncode == 0
            common = gitfiles.run(repo, "rev-parse", "--git-common-dir", timeout=30)
            branch = gitfiles.run(repo, "branch", "--show-current", timeout=30)
            story = STORY_BRANCH.fullmatch(branch.stdout.strip())
            merged = merged or bool(story and landing_sha(repo, default, story.group(1)))  # a landed story is a new squashed commit, never an ancestor
        except OSError:
            continue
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
    touched = _last_touched(wt)
    if not touched:
        return "its folder cannot be read"
    if time.time() - touched < FRESH_HOURS * 3600:
        return f"used in the last {FRESH_HOURS} hours, so a builder may still be working in it"
    return ""


def _last_touched(wt: Worktree) -> float:
    """The newest change time of the folder, its .git file and the index git keeps for it. Any git command a builder runs
    rewrites that index, so an idle worktree shows its age and an active one shows it. 0 when none of them can be read."""
    found = gitfiles.run(wt.path, "rev-parse", "--git-dir", timeout=30)
    if found.returncode:
        return 0.0  # without the index's age an active worktree looks idle
    gitdir = found.stdout.strip()
    stamps = []
    for path in (wt.path, wt.path / ".git", wt.path / gitdir / "index"):
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            pass
    return max(stamps, default=0.0)


def _claimed(number: str) -> bool:
    """True while a dispatch claim on this story number is younger than CLAIM_HOURS, in any repo. The claims are written by cmd_dispatch."""
    from log_action import CLAIM_HOURS  # noqa: PLC0415 -- log_action reaches this module at import, so a top import is circular
    claims = gh_budget.read_claims()
    now = time.time()
    return any(key.endswith(f"#{number}") and isinstance(v, dict) and now - float(v.get("at", 0)) < CLAIM_HOURS * 3600
               for key, v in claims.items())


def _runs_olivercode(path: Path) -> bool:
    """True when PATH holds the running code or the target of the installed CLAUDE.md link, so removing it breaks the install."""
    return inside(OC_ROOT, path) or inside(claude_dir() / "CLAUDE.md", path)


def clean(cfg: Config | None = None, apply: bool = False) -> list[str]:
    """Lines saying what happens to each worktree: merged and clean ones are removed unless OliverCode runs from them or held_reason
    keeps them, and the rest are kept and why. The origin branches remote_branches finds follow."""
    cfg = cfg or config()
    lines = []
    for wt in list(worktrees(cfg)):
        if _runs_olivercode(wt.path):
            lines.append(f"KEEP   {wt.path} (OliverCode runs from it)")
        elif wt.dirty:
            lines.append(f"KEEP   {wt.path} (uncommitted changes)")
        elif not wt.merged:
            lines.append(f"KEEP   {wt.path} (finish or discard {_story_of(wt)}: branch {wt.branch or 'detached'} has commits not on {_default_ref(wt.path)})")
        elif held := held_reason(wt):
            lines.append(f"KEEP   {wt.path} ({held})")
        elif apply:
            done = gitfiles.run(wt.common, "worktree", "remove", str(wt.path), timeout=30)
            lines.append(f"REMOVE {wt.path}" if done.returncode == 0 else f"FAILED {wt.path}: {done.stderr.strip()[:80]}")
            if done.returncode == 0 and _reading and _reading[-1] is not None:  # the shared list no longer holds it
                _reading[-1] = [w for w in _reading[-1] if w is not wt]
        else:
            lines.append(f"REMOVE {wt.path} (merged and clean; run with --apply)")
    return lines + remote_branches(cfg, apply=apply)


def checked_out(listing: str) -> set[str]:  # branches `git worktree list --porcelain` shows: a session may be live, so never touched
    return {l[len("branch refs/heads/"):] for l in listing.splitlines() if l.startswith("branch refs/heads/")}


def reclaim(cfg: Config | None = None) -> list[str]:
    """Remove each story/N worktree and its local branch when story N is closed, the worktree is clean, nothing holds it and every commit on its branch has an
    equivalent change on the engine branch (`git cherry` lists none unmatched). A story GitHub cannot say is closed stays. One line `REMOVE path (branch b)` or
    `FAILED path: why` per worktree."""
    opened: dict[Path, set[str] | None] = {}
    lines = []
    for wt in list(worktrees(cfg or config())):
        story = STORY_BRANCH.fullmatch(wt.branch)
        if not story or wt.dirty or _runs_olivercode(wt.path) or held_reason(wt):
            continue
        if wt.common not in opened:
            slug = repo_state.origin(wt.common, timeout=30)
            rows = open_issues.fetch(slug) if slug else None
            opened[wt.common] = None if rows is None else {str(r["number"]) for r in rows}
        if opened[wt.common] is None or story.group(1) in opened[wt.common]:
            continue
        if not held_by_default(wt.path, "HEAD", _default_ref(wt.path)):
            continue
        done = gitfiles.run(wt.common, "worktree", "remove", str(wt.path), timeout=30)
        if done.returncode == 0:
            done = gitfiles.run(wt.common, "branch", "-D", wt.branch, timeout=30)  # -D: a squashed land never makes the branch an ancestor
        lines.append(f"REMOVE {wt.path} (branch {wt.branch})" if done.returncode == 0 else f"FAILED {wt.path}: {done.stderr.strip()[:80]}")
        if _reading and _reading[-1] is not None and not os.path.lexists(wt.path):  # the shared list no longer holds it
            _reading[-1] = [w for w in _reading[-1] if w is not wt]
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
    if not cfg.root.is_dir():
        return []
    lines = []
    for repo in sorted(cfg.root.iterdir()):
        if repo.name.startswith("_") or not (repo / ".git").is_dir():
            continue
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
            # The lease makes the push refuse if origin's branch has moved since the merge check, so unmerged commits survive.
            sha = gitfiles.run(repo, "rev-parse", "--verify", "--quiet", ref, timeout=30).stdout.strip()
            done = gitfiles.run(repo, "push", f"--force-with-lease=refs/heads/{name}:{sha}", "origin", "--delete", name, timeout=30)
            lines.append(f"REMOVE {repo.name}: {ref} (changes already on {default})" if done.returncode == 0
                         else f"FAILED {repo.name}: {ref} {done.stderr.strip()[:80]}")
    return lines


# --- the creation gate -------------------------------------------------------------------------

_VALUE_OPTIONS_ADD = {"-b", "-B", "--reason"}
_VALUE_OPTIONS_CLONE = {"-b", "--branch", "--depth", "-o", "--origin", "--reference", "--separate-git-dir",
                        "--template", "-c", "--config", "-j", "--jobs", "--filter", "-u", "--upload-pack", "--shallow-since"}


def _positional(args: list[str], value_options) -> list[str]:
    """The arguments that are not options, skipping the value each of `value_options` takes."""
    skip, positional = False, []
    for a in args:
        if skip:
            skip = False
        elif a in value_options:
            skip = True
        elif not a.startswith("-"):
            positional.append(a)
    return positional


def violation(command_words: list[str], cwd: Path, cfg: Config | None = None) -> str:
    """The refusal text when `git worktree add` or `git clone` would create a checkout outside its home, or ''."""
    cfg = cfg or config()
    words = list(command_words)
    if "git" not in words:
        return ""
    rest = words[words.index("git") + 1:]
    while rest and rest[0].startswith("-"):
        if rest[0] == "-C" and len(rest) > 1:
            cwd = cwd / _p(rest[1])  # git resolves every relative path from the -C folder
        rest = rest[2:] if rest[0] in ("-C", "-c", "--git-dir", "--work-tree") else rest[1:]
    if rest[:2] == ["worktree", "add"]:
        positional = _positional(rest[2:], _VALUE_OPTIONS_ADD)
        if not positional:
            return ""
        dest = (cwd / _p(positional[0])).resolve()
        if not inside(dest, cfg.worktrees) and not any(inside(dest, a) for a in cfg.allow):
            return (f"Worktrees live under {cfg.worktrees.name}, so this one goes in {cfg.worktrees.name}/{dest.name}. "
                    "See docs/RULES.md, File locations.")
    elif rest[:1] == ["clone"]:
        positional = _positional(rest[1:], _VALUE_OPTIONS_CLONE)
        if not positional:
            return ""
        name = re.sub(r"\.git$", "", positional[0].rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1])
        dest = (cwd / _p(positional[1])).resolve() if len(positional) > 1 else (cwd / name).resolve()
        if not inside(dest, cfg.root) and not any(inside(dest, a) for a in cfg.allow):
            return f"Repos live under the repo root, so clone it as {dest.name}. See docs/RULES.md, File locations."
        owner = re.search(r"github\.com[:/]([^/:\s]+)/", positional[0])
        if belongs_to_other_device(name, f"{owner.group(1)}/{name}" if owner else None):
            return f"{name} belongs to another device and never lives on this machine, so do not clone it. See docs/RULES.md, Execution."
    return ""


def repo_create_violation(command_words: list[str], cwd: Path) -> str:
    """The refusal text when `gh repo create` would publish a folder that has no origin, or ''.

    An agent never creates a GitHub repo for a folder: a folder without an origin is reported to the owner (#637)."""
    words = list(command_words)
    if "gh" not in words:
        return ""
    rest = words[words.index("gh") + 1:]
    if rest[:2] != ["repo", "create"]:
        return ""
    args = rest[2:]
    source = None
    for i, a in enumerate(args):
        if a == "--source" and i + 1 < len(args):
            source = args[i + 1]
        elif a.startswith("--source="):
            source = a.split("=", 1)[1]
    positional = _positional(args, {"--source", "-d", "--description", "-h", "--homepage", "-g", "--gitignore", "-l", "--license",
                                    "-p", "--template", "-r", "--remote", "--team"})
    if source is None and positional:
        return ""  # a new empty repo by name touches no folder
    folder = (cwd / _p(source)).resolve() if source else cwd.resolve()
    if (folder / ".git").exists() and repo_state.origin(folder, timeout=30):
        return ""
    return (f"{folder.name} has no origin, and no agent creates a GitHub repo for a folder: report the folder to the owner "
            "and stop. See docs/RULES.md, Execution.")
