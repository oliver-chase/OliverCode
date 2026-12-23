"""The checks `olivercode update` makes before it pulls, and the update command that runs them. Each refusal names the one command that fixes it.

Only a change to a tracked file makes the checkout dirty. A per-user file the checkout keeps untracked or ignored,
such as olivercode.local.json, never blocks an update unless the release adds a file at the
same path. Every fix runs without write access to origin, so a user who cannot push is never told to push (#762).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from lib import agent_loop, board_api, failure_log, gitfiles, local_config, placement, repo_gates, repo_state
from lib.local_config import FROM_UPDATE_ENV, OC_ROOT

def _git_path(root: Path, name: str) -> Path:
    out = Path(gitfiles.run(root, "rev-parse", "--git-path", name).stdout.strip())
    return out if out.is_absolute() else root / out


def _lines(proc: subprocess.CompletedProcess) -> set[str]:
    return {line for line in proc.stdout.splitlines() if line.strip()}


def detached(root: Path) -> bool:
    """True when HEAD names no branch, as a steady copy on the stable tag does. Such a checkout moves to the tag, not a pull (#1611)."""
    return gitfiles.run(root, "symbolic-ref", "-q", "HEAD").returncode != 0


def stable_commit(root: Path) -> str | None:
    """The commit the fetched stable tag names, or None when origin has no stable tag (#1611)."""
    out = gitfiles.run(root, "rev-parse", "--verify", "--quiet", "refs/tags/stable^{commit}")
    return out.stdout.strip() if out.returncode == 0 else None


def move_to_stable(root: Path) -> tuple[str, str] | None:
    """Check out the stable tag's commit and return (old HEAD, new HEAD), or None when git refused (#1611).
    `checkout` leaves a tracked edit alone, so the caller has already refused a dirty checkout."""
    old = gitfiles.run(root, "rev-parse", "HEAD").stdout.strip()
    if gitfiles.run(root, "checkout", "--quiet", "--detach", "refs/tags/stable").returncode != 0:
        return None
    return old, gitfiles.run(root, "rev-parse", "HEAD").stdout.strip()


def rewritten(root: Path) -> bool:
    """True when the remote history was rewritten: the upstream holds a replaced copy of a commit this checkout holds, matched by subject (#1032).
    A local commit beside an ordinary release shares no subject with it, so it is not a rewrite and stays refused (#785).
    Reads refs already fetched, so the caller fetches first."""
    up = gitfiles.upstream(root)
    theirs = gitfiles.run(root, "log", "--format=%s", f"HEAD..{up}")
    mine = gitfiles.run(root, "log", "--format=%s", f"{up}..HEAD")
    if theirs.returncode != 0 or mine.returncode != 0:
        return False
    return bool(_lines(mine) & _lines(theirs))


def realign(root: Path) -> tuple[str, str] | None:
    """Save the old main to a free backup branch and reset to the upstream. Returns (backup branch, upstream), or None when git refused (#1032).
    `reset --keep` leaves a tracked edit alone, so the caller has already refused a dirty checkout."""
    target = gitfiles.upstream(root)
    backup = gitfiles.free_branch(root)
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
        stranded = gitfiles.commits(root, "HEAD", "--not", "--branches", "--remotes=origin")
        if stranded:  # a move to the tag would leave these on no ref, so the fix names a branch that keeps them
            return (f"this detached checkout holds {len(stranded)} commit(s) that no branch or origin ref holds: {'; '.join(stranded)}. "
                    "The fix keeps them on a local branch", f"git -C {q} branch {gitfiles.free_branch(root)}")
        if stable_commit(root) is None:
            return ("origin has no stable tag to move this checkout to", f"git -C {q} switch main")
        return _untracked_clash(root, _lines(gitfiles.run(root, "diff", "--name-only", "HEAD", "refs/tags/stable")), q)
    if gitfiles.run(root, "rev-parse", "--abbrev-ref", "@{u}").returncode != 0:
        return ("this branch has no upstream to pull from", f"git -C {q} branch --set-upstream-to=origin/main")
    if gitfiles.run(root, "fetch", "--quiet").returncode != 0:
        return ("could not fetch from origin", f"git -C {q} fetch")
    behind = int(gitfiles.run(root, "rev-list", "--count", "HEAD..@{u}").stdout.strip() or 0)
    held = gitfiles.ahead_commits(root)
    if held and not rewritten(root):  # a checkout that holds commits origin lacks is refused, and the fix moves them to a branch (#785)
        more = f", and origin has {behind} more" if behind else ""
        return (f"{len(held)} commit(s) on this checkout are not on origin{more}: {'; '.join(held)}. The fix keeps them on a local branch, "
                f"needs no write access to origin, and leaves the checkout level with {gitfiles.upstream(root)}", gitfiles.ahead_fix(root))
    incoming = _lines(gitfiles.run(root, "diff", "--name-only", "HEAD", "@{u}")) if behind else set()
    return _untracked_clash(root, incoming, q)


def command_update(oc_root: Path | None = None, story: str | None = None) -> int:
    """Pull this checkout's tracking branch, re-run install, sync the hooks of OliverCode's private repos.

    The hook sync names each adopted repo outside privateRepos whose hooks or test runner differ and writes nothing in it.

    A dirty, mid-rebase or diverged checkout, or a detached one whose commits no branch holds, is refused before anything changes (`problem`).

    Install runs on every update because a pull can add a skill or a Claude Code hook,
    and only install links those into ~/.claude; without it a second device kept the
    files of a new skill with no link to them. Install and sync-hooks run as new
    processes, so they use the code the pull just brought in, never the copy this
    process loaded before it.

    On a fork `origin` is the FORK, so this does not fetch upstream framework changes: a fork
    pulls upstream by hand. That is a deliberate act with real merge consequences -- a fork carries
    local edits to CLAUDE.md, contracts, and templates, which is the whole point of forking -- so
    update does not automate it.

    With `story` the hook sync commits each repo's changed hooks under that story (sync-hooks --commit).

    Every end writes one `update` row to the run log with the exit code, the commit before and after and, on a failure,
    the step: checkout, pull, install or sync-hooks (#1731).
    """
    root = oc_root or OC_ROOT
    before = gitfiles.out(root, "rev-parse", "HEAD").strip()
    at = ["checkout"]  # the step in progress, or the one that failed
    code = None  # stays None when a step raises
    try:
        code = _update(root, story, at)
        return code
    finally:
        code = 1 if code is None else code
        agent_loop.append_run_log({"check": "update", "code": code, **({"step": at[0]} if code else {}), "before": before,
                                   "after": gitfiles.out(root, "rev-parse", "HEAD").strip(), "at": failure_log.stamp()})


def _included_to_sync(oc_root: Path) -> list[Path]:
    """The checkouts under repoRoot the owner included, when repairIncluded is on, whose hooks or test runner differ. Any other repo is left out."""
    if not local_config.setting("repairIncluded"):
        return []
    templates = repo_gates.hook_templates(oc_root)
    return [p for p in repo_state.repos_under_root(placement.config().root, oc_root)
            if p.name in local_config.included_repos() and p.name not in local_config.setting("excludedRepos")
            and (repo_gates.hooks_differ(p, templates, repo_gates.hook_variant(p)[0]) or repo_gates.runner_state(oc_root, p) == "older")]


def _repair_story(path: Path) -> str | None:
    """The number of the open story titled for this repo's hook sync, filed in Ready under the repo's own errorEpic when none is open.
    None when the epic is neither open nor closed, the open stories cannot be read, or the story was not filed."""
    found = board_api.epic_of(path, OC_ROOT, asked={}) if local_config.has_backlog_config(path) else None
    if not found or found[2] not in ("open", "closed"):
        return None
    slug, epic, _ = found
    title = f"Sync the hooks of {path.name}"
    listed = board_api.gh_api([f"repos/{slug}/issues?state=open&per_page=100"])
    if listed.returncode:  # a failed read files nothing, so a retry never doubles the story
        return None
    try:
        same = [i["number"] for i in json.loads(listed.stdout) if i.get("title") == title and "pull_request" not in i]
    except (ValueError, KeyError, TypeError):
        return None
    if same:
        return str(same[0])
    body = (f"`olivercode update` finds the hooks or test runner of {path} differ from OliverCode's current copy, so syncing them needs a story to cite.\n\n"
            f"Fit: run `olivercode sync-hooks --repo {path} --commit` and commit the synced hook files.\n\nEpic: #{epic}\nBlocked by: none.\nPriority: P2.\nSize: S\n")
    number = board_api.file_story(slug, path, title, body, board_api.gh_api, status="Ready")
    return str(number) if number else None


def _close_repair_story(path: Path, number: str) -> None:
    """Close the hook-sync story once its sync commit landed, so a drain never picks up finished work. A refused close
    leaves it open, and the next update reuses it."""
    board_api.gh_api(["-X", "PATCH", f"repos/{gitfiles.origin_of(path)}/issues/{number}", "-f", "state=closed"])


def _update(root: Path, story: str | None, at: list[str]) -> int:
    """The steps of command_update. Each names itself in at[0] as it starts."""
    stuck = problem(root)
    on_tag = detached(root)  # a steady copy on the stable tag has no branch to rewrite or pull (#1611)
    if not stuck and not on_tag and rewritten(root):  # origin replaced commits this checkout holds (#1032)
        saved = realign(root)
        if not saved:
            print("olivercode update changed nothing: could not save the old main to a backup "
                  "branch and realign.")
            q = shlex.quote(str(root))
            print(f"Fix: git -C {q} branch {gitfiles.free_branch(root)} && "
                  f"git -C {q} reset --keep {gitfiles.upstream(root)}")
            return 1
        print(f"origin's history was rewritten. The old main is saved on branch {saved[0]}, and this checkout now matches {saved[1]}.")
    if stuck:
        what, fix = stuck
        print(f"olivercode update changed nothing: {what}.")
        print(f"Fix: {fix}")
        return 1
    if on_tag:
        moved = move_to_stable(root)
        if not moved:
            print("olivercode update changed nothing: git could not check out the stable tag.")
            print(f"Fix: git -C {shlex.quote(str(root))} checkout --detach refs/tags/stable")
            return 1
    else:
        at[0] = "pull"
        pull_code = subprocess.run(["git", "-C", str(root), "pull", "--ff-only"]).returncode
        if pull_code != 0:
            print("olivercode update stopped: git could not fast-forward this checkout.")
            print(f"Fix: git -C {shlex.quote(str(root))} pull --ff-only")
            return pull_code
    launcher = [sys.executable, str(root / "scripts" / "olivercode")]
    at[0] = "install"
    # FROM_UPDATE_ENV tells install it is update's own call, so it never runs the `olivercode repos` walkthrough even on a
    # first install run from the owner's own terminal: only a user running `install` or `repos` by hand ever asks (#3315).
    install_code = subprocess.run([*launcher, "install"], env={**os.environ, FROM_UPDATE_ENV: "1"}).returncode
    at[0] = "sync-hooks"
    env = {**os.environ, FROM_UPDATE_ENV: "1"}
    sync_code = subprocess.run([*launcher, "sync-hooks", *(["--commit", "--story", story] if story else [])], env=env).returncode
    for path in _included_to_sync(root):  # each included repo gets its own story and its own sync
        ref = None if gitfiles.changed_paths(path, ".githooks", repo_gates.RUNNER) else _repair_story(path)
        code = subprocess.run([*launcher, "sync-hooks", "--repo", str(path), *(["--commit", "--story", ref] if ref else [])], env=env).returncode
        if ref and not code:  # the sync commit landed, so the story is done
            _close_repair_story(path, ref)
        sync_code = sync_code or code
    if install_code:
        at[0] = "install"  # the first failure names the row
    return install_code or sync_code
