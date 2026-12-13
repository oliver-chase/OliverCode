"""The main checkout of OliverCode or a private repo holds only landed work (#664).

`reason` is the pretool guard: an edit or commit in the main checkout is refused. `drift` is the check `olivercode health` and the
nightly job run: it names a main checkout that is ahead of origin, mid-rebase or holds conflict markers, each with its fix.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

from lib import agent_loop, update_state
from lib.local_config import OC_ROOT, private_repos
from lib import gitfiles

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")  # the tools that change a file

MARKERS = r"^(<<<<<<<|>>>>>>>) "


def fleet_roots() -> list[Path]:
    return [OC_ROOT.resolve(), *(p.resolve() for p in private_repos().values())]


def is_main_checkout(root: Path | None) -> bool:
    """The own checkout of OliverCode or a private repo, not one of its linked worktrees."""
    return bool(root) and (root / ".git").is_dir() and root.resolve() in fleet_roots()


def _shell_writes(command: str, cwd: Path) -> list[Path]:
    """The files a command writes: redirect targets, tee, cp, mv, touch and `sed -i` files, read from the parsed
    command words so quoted text and comments name nothing."""
    from lib import policy
    found: list[Path] = []
    try:
        for words in policy.write_segments(command):
            name, rest = policy.head(words)
            found += [cwd / Path(t).expanduser() for t in policy._write_targets(name, rest) if t and not t.startswith("&")]
            cwd = Path(policy.after_cd(str(cwd), name, rest))  # a later write lands where the `cd` moved
    except ValueError:
        return []
    return [t for t in found if not str(t).startswith("/dev/")]


def reason(data: dict) -> str:
    """The refusal for an edit or commit made in the main checkout of OliverCode or a private repo, or an empty string."""
    from lib import repo_gates
    commit_guard = sys.modules.get("commit_guard")  # the hook loaded it already
    if commit_guard is None:  # by path: maintain and health have no hooks folder on the path
        hook = Path(__file__).resolve().parent.parent / "hooks" / "commit_guard.py"
        spec = importlib.util.spec_from_file_location("commit_guard", hook)
        commit_guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(commit_guard)
    tool_input = data.get("tool_input") or {}
    cwd = Path(data.get("cwd") or ".")
    command = tool_input.get("command") or ""
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    if path and data.get("tool_name") in EDIT_TOOLS:
        wheres = [(Path(path).parent if Path(path).is_absolute() else cwd, path)]
    elif command:
        wheres = [(w, "") for w, *_ in commit_guard._commits(command, cwd)] + [(t if t.is_dir() else t.parent, str(t)) for t in _shell_writes(command, cwd)]
        if not wheres:
            return ""
    else:
        return ""
    for where, path in wheres:
        while not where.is_dir() and where != where.parent:
            where = where.parent
        root = repo_gates.repo_root(where)
        if is_main_checkout(root):
            if path and Path(path).resolve().is_relative_to(root.resolve() / ".claude-optimization") and gitfiles.run(root, "check-ignore", "-q", path, timeout=30).returncode == 0:
                continue
            from lib import placement
            worktree = placement.config().worktrees / f"{root.name}-N"
            base = f"origin/{agent_loop.default_branch(root)}"
            return (f"Refused: {root.name}'s main checkout holds only landed work. "
                    f"Run `git worktree add -b story/N {worktree} {base}` to work in a worktree, "
                    f"then `olivercode land WORKTREE STORY` to put the commit on {base}.")
    return ""


def ahead_refusal(root: Path) -> str:
    """The commits a checkout holds that origin/main lacks, each with its author, and the one command that moves them to a branch;
    empty when it holds none. The SessionStart check, `olivercode health`, `update` and `complete_story` all say this (#785)."""
    head = gitfiles.run(root, "rev-parse", "--abbrev-ref", "HEAD", timeout=30).stdout or ""
    if head.strip() != agent_loop.default_branch(root):  # a story branch is ahead by design
        return ""
    commits = update_state.ahead_commits(root)
    if not commits:
        return ""
    behind = int(gitfiles.run(root, "rev-list", "--count", f"HEAD..{update_state.upstream(root)}", timeout=30).stdout.strip() or 0)
    diverged = f" and trails it by {behind}, so a merged fix cannot reach it and the old hooks keep running (#823)" if behind else ""
    up = update_state.upstream(root)
    held = "; ".join(commits)
    return (f"{root.name} holds {len(commits)} commit(s) that {up} lacks{diverged}: {held}. "
            f"Run `{update_state.ahead_fix(root)}` to move them to a local branch "
            f"and leave the checkout level with {up}")


def main_checkout_lag(root: Path, fetch: bool = False, branch: str = "main") -> tuple[int, str]:
    """(commits the checkout trails origin/main by, its state): 'clean' when it is on main with no edits and no local commits, so
    a fast-forward is safe, else 'edited', 'diverged' or 'off main'. Fetches first when asked."""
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


def fast_forward(root: Path, fetch: bool = False, branch: str = "main") -> tuple[int, str, bool]:
    """Fast-forward the checkout to origin/main when it is clean. Returns (commits behind before, state, whether it moved);
    an edited, diverged or off-main checkout is left alone."""
    behind, state = main_checkout_lag(root, fetch=fetch, branch=branch)
    moved = bool(behind) and state == "clean" and gitfiles.run(root, "merge", "-q", "--ff-only", f"origin/{branch}", timeout=60).returncode == 0
    return behind, state, moved


def stale_refusal(root: Path) -> str:
    """The reason a checkout behind origin/main cannot fast-forward (edited or off main), with its fix, or empty (#823).
    A diverged checkout is named by ahead_refusal."""
    if (root / ".git").is_file():  # a story worktree sits off main by design and is never the installed checkout
        return ""
    branch = agent_loop.default_branch(root)  # the install's own branch: staging for an engineBranch owner (#2599)
    behind, state = main_checkout_lag(root, branch=branch)
    if not behind or state in ("clean", "unknown", "diverged"):
        return ""
    head = f"{root.name} trails origin/{branch} by {behind} commit(s) and is {state}, so it cannot fast-forward and the merged fixes are not live. "
    if state == "off main":
        return head + f"Run `git -C {root} checkout {branch}`, then `olivercode update`"
    return head + "Commit the edits to a branch or discard them, then run `olivercode update`"


def drift(root: Path) -> list[str]:
    """One line per way this main checkout has drifted from origin/main, each with its fix. Reads only refs already fetched."""
    if not (root / ".git").is_dir():
        return []
    lines = [found for found in (ahead_refusal(root), stale_refusal(root)) if found]
    for folder in ("rebase-merge", "rebase-apply"):
        if (root / ".git" / folder).is_dir():
            if subprocess.run(["pgrep", "-x", "git"], capture_output=True).returncode == 0:
                lines.append(f"{root.name}'s main checkout is mid-rebase. Finish it with `git rebase --continue`, or run `git rebase --abort`")
            else:
                lines.append(f"{root.name}'s main checkout has a paused rebase and no git process runs. Resolve any conflict and run `git -C {root} rebase --continue` first. "
                             f"`git -C {root} rebase --abort` discards the rebase's work, so use it only when that work is not wanted")
    marked = gitfiles.run(root, "grep", "-lE", MARKERS, timeout=30)
    if marked.returncode == 0 and marked.stdout.strip():
        files = marked.stdout.split()
        lines.append(f"{root.name}'s main checkout holds conflict markers in {', '.join(files[:3])}. Resolve them, or restore a file with `git -C {root} checkout -- FILE`")
    return lines
