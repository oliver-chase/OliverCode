"""Launcher commands that act on OliverCode and the repos that run its hooks: backlog-setup, sync-hooks and update."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from lib import backlog_setup as _backlog_setup
from lib import agent_loop, failure_log, gitfiles, placement, repo_gates, repo_profiles, update_state
from lib import repo_state as _repo_state
from lib.cli import require_dir, take_flag
from lib.cmd_repo import hand_changes, repo_visibility
from lib.gitfiles import commit_after, commit_changes
from lib.local_config import OC_ROOT, load_local
from lib.local_config import private_repos as _private_repos


def command_backlog_setup(argv: list[str]) -> int:
    """`olivercode backlog-setup [DIR] [--apply [--commit --story REF]]`: see lib/backlog_setup.py and docs/SETUP.md."""
    apply, rest = take_flag(argv, "--apply")
    commit, rest = take_flag(rest, "--commit")
    story = None
    if "--story" in rest and rest.index("--story") + 1 < len(rest):
        at = rest.index("--story")
        story, rest = rest[at + 1], rest[:at] + rest[at + 2:]
    if len(rest) > 1 or (rest and rest[0].startswith("-")) or (commit and not (apply and story)):
        print("Usage: olivercode backlog-setup [DIR] [--apply [--commit --story REF]]")
        return 1
    target = Path(rest[0] if rest else ".").expanduser()
    if target.is_dir() and _repo_state.skipped(target.resolve().name, target):
        return 0
    if not require_dir(target):
        return 1
    if not commit:
        return _backlog_setup.run_setup(target, apply, _backlog_setup.Api(), OC_ROOT)
    code: list[int] = []
    result = commit_after(target.resolve(), lambda: code.append(_backlog_setup.run_setup(target, apply, _backlog_setup.Api(), OC_ROOT)),
                          f"Set up the board config and hooks with backlog-setup ({gitfiles.story_ref(story)})", "The repo's backlog config and commit-msg hook now match the board.")
    print(f"  [COMMIT] {target.resolve().name}: {result}")
    return code[0] if code else 1


def _install_hook_pair(repo_path: Path, templates_dir: Path, private_repo: bool) -> None:
    """Idempotently deploy the hook template(s) + hooksPath config to one repo.

    A public repo gets the public template as its live `pre-commit`. A private repo
    (private_repo=True) gets the private template's content deployed AS `pre-commit`,
    because git only auto-invokes that exact filename. No second copy is written, and a
    leftover `pre-commit-private` from an earlier sync is deleted.

    Also deploys `commit-msg` (story reference on every commit) and `pre-push` (force-push/history-rewrite block, secret scan on the push
    range). It has no public/private variant: what is safe to push does not differ by
    repo visibility the way commit-time PII checks do.

    A repo's own pre-commit.local file is never written here. The private
    hook runs it when it exists (GATE-LOCAL-1).

    docs/GATES.md holds the per-variant gate table.
    """
    hooks_dir = repo_path / ".githooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    live_source = templates_dir / ("pre-commit-private" if private_repo else "pre-commit")
    live_target = hooks_dir / "pre-commit"
    live_target.write_bytes(live_source.read_bytes())
    live_target.chmod(0o755)

    (hooks_dir / "pre-commit-private").unlink(missing_ok=True)

    # Both are deployed even for a declared pre-commit variant: what is safe to push and the story reference
    # every commit carries do not depend on which commit gates a repo runs. A `commit-msg.optout` file is never written or removed here.
    for name in ("pre-push", "commit-msg"):
        _backlog_setup.deploy_hook(hooks_dir, templates_dir, name)
    _set_hooks_path(repo_path)


def _set_hooks_path(repo_path: Path) -> None:
    """Point git at the repo's .githooks, so every hook sync-hooks installs runs. A repo that already runs its own hooks folder keeps it."""
    if repo_profiles.own_hooks_path(repo_path):
        return
    subprocess.run(["git", "-C", str(repo_path), "config", "core.hooksPath", ".githooks"], check=True)


HOOK_FILES = ("pre-commit", "pre-commit-private", "pre-push", "commit-msg")  # every file a sync can write or delete


MANAGED_PATHS = tuple(f".githooks/{n}" for n in HOOK_FILES)

VALIDATE = "scripts/validate.sh"
RUNNER = "scripts/smoke_runner.py"  # a repo's copy of the parallel test runner, which sync updates and never creates (#1610)
RUNNER_SOURCE = "scripts/lib/smoke_runner.py"
QUEUE_BLOCK_MARK = b"# managed:validate-queue"  # the first line of the block an older release wrote into validate.sh (#1315)


def _without_queue_block(data: bytes) -> bytes | None:
    """validate.sh bytes without its managed validate-queue block, or None when the block is absent or not closed.

    The block runs from its marker line to the `fi` that closes its outer `if`, and the blank line after it goes too.
    Nested if/fi pairs inside it are counted; nothing else in the file is touched."""
    lines = data.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.lstrip().startswith(QUEUE_BLOCK_MARK)), None)
    if start is None:
        return None
    depth = 0
    for end in range(start, len(lines)):
        code = lines[end].strip()
        if code.startswith(b"if "):
            depth += 1
        elif code == b"fi":
            depth -= 1
            if depth == 0:
                after = end + 1 + (1 if end + 1 < len(lines) and not lines[end + 1].strip() else 0)
                return b"".join(lines[:start] + lines[after:])
            if depth < 0:
                return None
    return None


def _remove_queue_block(repo_path: Path) -> None:
    """Take the validate-queue block out of the repo's scripts/validate.sh, if it holds one. Every other byte and the file mode stay (#1601)."""
    script = repo_path / VALIDATE
    if script.is_file():
        kept = _without_queue_block(script.read_bytes())
        if kept is not None:
            script.write_bytes(kept)


def _runner_state(oc_root: Path, repo_path: Path) -> str:
    """"" when the repo holds no test runner or OliverCode's copy, "older" when its copy is an earlier shipped version, which an update
    replaces, and "edited" when it matches no shipped version or its history cannot be read, which an update leaves (#1645)."""
    copy = repo_path / RUNNER
    if not copy.is_file() or copy.read_bytes() == (oc_root / RUNNER_SOURCE).read_bytes():
        return ""
    return "older" if gitfiles.shipped(oc_root, RUNNER_SOURCE, copy) else "edited"


def _update_runner(oc_root: Path, repo_path: Path) -> None:
    if _runner_state(oc_root, repo_path) == "older":
        (repo_path / RUNNER).write_bytes((oc_root / RUNNER_SOURCE).read_bytes())


def _incoming(oc_root: Path, repo_path: Path, templates_dir: Path, private_repo: bool) -> dict[str, bytes]:
    """The bytes a sync leaves at each path it may write or delete, for hand_changes."""
    live = "pre-commit-private" if private_repo else "pre-commit"
    new = {rel: (templates_dir / (live if name.startswith("pre-commit") else name)).read_bytes()
           for name, rel in zip(HOOK_FILES, MANAGED_PATHS) if name != "pre-commit-private" or os.path.lexists(repo_path / rel)}
    if _has_queue_block(repo_path):  # sync takes out only the block and every edit stays, so only a link out of the repo stops it
        new[VALIDATE] = (repo_path / VALIDATE).read_bytes()
    if os.path.lexists(repo_path / RUNNER) and _runner_state(oc_root, repo_path) != "edited":  # an edited runner is never written
        new[RUNNER] = (oc_root / RUNNER_SOURCE).read_bytes()
    return new


def _hook_snapshot(repo_path: Path) -> dict:
    """Each synced file's bytes and executable bit before sync runs, and whether git already saw it changed.

    validate.sh joins the snapshot only while it holds the queue block, so a validate.sh with no block is never
    committed by sync, even when it has the owner's uncommitted edits.

    A path whose git status is not empty (modified, staged, deleted or untracked) differs for a reason that
    is not sync's, so the commit step leaves that repo alone."""
    paths = (MANAGED_PATHS + ((VALIDATE,) if _has_queue_block(repo_path) else ())
             + ((RUNNER,) if (repo_path / RUNNER).is_file() else ()))
    snap = {}
    status = gitfiles.run(repo_path, "status", "--porcelain", "--untracked-files=all", "--", *paths).stdout.splitlines()
    changed = {line[3:].split(" -> ")[-1].strip('"') for line in status}
    for rel in paths:
        path = repo_path / rel
        snap[rel] = {"data": path.read_bytes() if path.is_file() else None,
                     "exec": path.is_file() and os.access(path, os.X_OK), "dirty": rel in changed}
    return snap


def _has_queue_block(repo_path: Path) -> bool:
    script = repo_path / VALIDATE
    return script.is_file() and _without_queue_block(script.read_bytes()) is not None


def _differs(repo_path: Path, rel: str, was: dict) -> bool:
    """True when the file at REL no longer holds the bytes and executable bit the snapshot WAS recorded with."""
    path = repo_path / rel
    return (path.read_bytes() if path.is_file() else None, path.is_file() and os.access(path, os.X_OK)) != (was["data"], was["exec"])


def _put_back(repo_path: Path, before: dict, rels: list[str]) -> None:
    """Write each of RELS back as the snapshot BEFORE holds it: its bytes and executable bit, or no file when it had none."""
    for rel in rels:
        was, path = before[rel], repo_path / rel
        if was["data"] is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(was["data"])
            path.chmod(0o755 if was["exec"] else 0o644)


def _commit_synced(name: str, repo_path: Path, before: dict, story: str, archived: str | None = None, kept: tuple[str, ...] = ()) -> None:
    """Commit the files sync changed in one repo, by explicit path, and print one line about it.

    Never pushes and never skips the repo's own hooks: a refusal is reported and the paths are unstaged. A path in KEPT is one sync
    leaves as it is, such as an edited test runner, so uncommitted work there is the owner's and is never committed (#1645)."""
    def say(text: str) -> None:
        print(f"  [COMMIT] {name}: {text}")

    state = archived or _repo_state.archived(repo_path)
    if state:
        return say(f"not committed, {state} on GitHub")
    if gitfiles.run(repo_path, "rev-parse", "-q", "--verify", "HEAD").returncode != 0:
        return say("not committed, the repo has no commits")
    changed, already = [], []
    foreign = []  # uncommitted edits that sync overwrote, so they were not the template (#1032)
    for rel, was in before.items():
        path = repo_path / rel
        differs = _differs(repo_path, rel, was)
        deleted = was["dirty"] and was["data"] is None  # the owner deleted it to accept the new hook (docs/GATES.md, "Kept hooks")
        if (differs and was["dirty"] and not deleted) or (rel in kept and was["dirty"]):
            foreign.append(rel)
        elif differs:
            changed.append(rel)
        elif was["dirty"] and (path.is_file() or (deleted and rel == ".githooks/pre-commit-private")):
            already.append(rel)  # uncommitted but already what sync leaves there, so commit it
    if foreign:  # put the owner's edits back, so a re-run asks again instead of committing the template over them
        _put_back(repo_path, before, [rel for rel in foreign if _differs(repo_path, rel, before[rel])])  # an untouched file is never rewritten
        return say(f"not committed, {', '.join(foreign)} already had uncommitted changes that are not the template, so they are kept as they were. "
                   "Tell me whether those edits are yours, then commit or discard them and re-run")
    changed += already
    if not changed:
        return say("nothing to commit")
    kind = " and ".join((["hook files"] if changed != [RUNNER] else []) + (["test runner"] if RUNNER in changed else []))
    say(commit_changes(repo_path, changed, _message(kind, story, f"This repo now matches OliverCode's current copy of its {kind}.")))


def _sync_one(name: str, repo_path: Path, failed: list[str], install, ok_line: str, commit: bool, story: str | None,
              kept: tuple[str, ...] = ()) -> bool:
    """Run one repo's install, print `ok_line` and commit the change when asked; a repo whose git config fails is reported and the rest still sync."""
    before = _hook_snapshot(repo_path) if commit else {}
    try:
        install()
        print(ok_line)
        if commit:
            _commit_synced(name, repo_path, before, story, kept=kept)
        return True
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"  [FAIL] {name}: {exc}")
        failed.append(name)
        return False


def _name_unsynced(oc_root: Path, adopted: list[Path] | None = None) -> None:
    """Name each cloned repo in an older release's fleet registry that sync-hooks does not reach, so none goes stale unseen (#1595).

    The registry is the first of these that exists, in the order that release read them.

    The fleet folder named by fleetRegistry, else ~/.olivercode/fleet, is named with its archive command when it has a GitHub origin (#1804)."""
    named = os.environ.get("OLIVERCODE_FLEET_REGISTRY") or load_local().get("fleetRegistry")
    fleet = Path(named or "~/.olivercode/fleet").expanduser()
    fleet = fleet.parent if fleet.is_file() else fleet  # shortcut: a registry file named as fleetRegistry means its folder, upgrade when fleetRegistry names only folders
    origin = _repo_state.origin(fleet) if (fleet / ".git").exists() else None
    if origin:
        print(f"  {fleet} is a fleet repo from an earlier release. To archive it on GitHub, run: gh repo archive {origin}")
    private = _private_repos().values()
    candidates = [Path(named or "~/.olivercode/fleet/repo-profiles.json").expanduser(),
                  *(root / "olivercode" / "repo-profiles.json" for root in private),
                  oc_root / "shared" / "repo-profiles.local.json"]
    registry = next((path for path in candidates if path.is_file()), None)
    if registry is None:
        return
    reached = {root.resolve() for root in [oc_root, *private, *(adopted or [])]}
    found = False
    try:
        moved = load_local().get("repoPaths") or {}
        for name, profile in json.loads(registry.read_text(encoding="utf-8"))["profiles"].items():
            path = oc_root.parent / Path(moved.get(name) or profile.get("path") or name).expanduser()
            if name.lower() != "olivercode" and (path / ".git").exists() and path.resolve() not in reached:
                print(f"  [NOT SYNCED] {name}: the hooks in {path} are no longer synced")
                found = True
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"  [NOT SYNCED] {registry} could not be read ({exc!r}), so the repos it lists are no longer synced and are not named")
        return
    if found:
        print(f"  {registry} lists them, and this release syncs the privateRepos in olivercode.local.json and the repos under repoRoot "
              "that hold QUALITY_BASELINE.md. They keep the hooks they have. List a repo in privateRepos only if it is private, since it gets the private hooks.")


FROM_UPDATE_ENV = "OLIVERCODE_FROM_UPDATE"  # update sets it for the hook sync it starts
UPDATE_COMMAND = re.compile(r"(?i)^\S*python.*[/ ]olivercode update( --story \S+)?$")


def _run_by_update() -> bool:
    """True when `olivercode update` started this process. An update from an older release, such as the one that brings
    this code in, sets no variable, so the parent's command line is read too (#1599)."""
    if os.environ.get(FROM_UPDATE_ENV):
        return True
    try:
        parent = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(os.getppid())], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False  # shortcut: an older update on a machine with no usable ps syncs like sync-hooks, drop the ps read once no release lacks the variable
    return bool(UPDATE_COMMAND.search(parent.stdout.strip()))


def _repos_under_root(oc_root: Path) -> list[Path]:
    """Every checkout under repoRoot except OliverCode, leaving out `_worktrees`, `_archive` and every other `_` folder."""
    root = placement.config().root
    return sorted(path for path in placement.checkouts(root)
                  if path.resolve() != oc_root.resolve() and not any(part.startswith("_") for part in path.relative_to(root).parts))


def _left_alone(name: str, root: Path, listed: bool) -> str:
    """Why sync-hooks writes nothing in this repo, or "". An archived repo is told apart by repo_state."""
    if not (root / ".git").exists():
        return f"no .git at {root}"
    if not listed and placement.is_worktree(root):
        return "a linked worktree"
    if not listed and not (root / "QUALITY_BASELINE.md").is_file():
        return "no QUALITY_BASELINE.md, so it has not adopted these hooks"
    own = repo_profiles.own_hooks_path(root)
    if own:
        return f"it runs its own hooks path, {own}"
    if placement.belongs_to_other_device(name, _repo_state.origin(root)):
        return "it belongs to another device (otherDeviceRepos or otherDeviceOwners)"
    return ""


def command_sync_hooks(oc_root: Path, commit: bool = False, story: str | None = None, repo: str | None = None) -> int:
    """Converge hooks + core.hooksPath in every private repo and every adopted one (OliverCode itself is not walked).

    A repo that holds scripts/smoke_runner.py gets OliverCode's current copy when its copy is an earlier shipped version, and a copy
    that matches no shipped version is left and named (#1645). A repo without the file is given none.

    An adopted repo is a checkout under repoRoot that holds QUALITY_BASELINE.md. It needs no list entry, and its GitHub
    visibility picks the variant, public when that cannot be read. A repo listed in privateRepos gets the private one.
    When `update` runs this, an adopted repo outside privateRepos is only read, and one whose hooks or runner differ is named.

    A repo where the sync would drop a check or a change made by hand, or write outside the repo, is kept: nothing in it is written
    or committed (docs/GATES.md, "Kept hooks").

    With commit=True each repo's changed files are then committed by path under `story`
    (see _commit_synced). The default writes files and commits nothing.

    With `repo` only that path is synced, and only it is committed. A path sync does not reach is named and nothing is written (#1784).
    """
    if commit and not story:
        print("sync-hooks --commit needs --story REF, the story from your backlog that the commit cites.")
        return 1
    if story:
        story = gitfiles.story_ref(story)
    templates_dir = repo_gates.hook_templates(oc_root)
    from_update = _run_by_update()
    updated = current = skipped = unsynced = kept = 0
    failed_repos: list[str] = []
    adopted: list[Path] = []

    private = _private_repos()
    listed_paths = {root.resolve() for root in private.values()}
    targets = [(name, root, True) for name, root in private.items()]
    targets += [(root.name, root, False) for root in _repos_under_root(oc_root) if root.resolve() not in listed_paths]
    if repo is not None:
        named = Path(repo).expanduser().resolve()
        targets = [target for target in targets if target[1].resolve() == named]
        if not targets:
            print(f"  [SKIP] {repo}: sync-hooks reaches only privateRepos entries and checkouts under repoRoot, and this path is "
                  "neither, so nothing was written")
            return 1
    for name, root, listed in targets:
        why = _left_alone(name, root, listed)
        if not listed and (root / "QUALITY_BASELINE.md").is_file():
            adopted.append(root)
        if why:
            print(f"  [SKIP] {name}: {why}")
        if why or _repo_state.skipped(name, root):
            skipped += 1
            continue
        visibility, unread = ("private", "") if listed else repo_visibility(_backlog_setup.origin_owner_name(root))
        is_private = visibility != "public"
        hooks_match = (not repo_gates.hook_problems(root, templates_dir, is_private, committed=False)
                       and not (root / ".githooks" / "pre-commit-private").exists() and not _has_queue_block(root))
        runner = _runner_state(oc_root, root)
        if runner == "edited":
            print(f"  [NOT SYNCED] {name}: {RUNNER} in {root} matches no shipped copy, so it is left unchanged")
        matches = hooks_match and runner != "older"
        read_only = from_update and not listed
        if read_only and not matches:
            differ = ([] if hooks_match else ["the hooks"]) + ([RUNNER] if runner == "older" else [])
            print(f"  [NOT SYNCED] {name}: {' and '.join(differ)} in {root} differ{'s' if differ == [RUNNER] else ''}, "
                  "and update writes into no repo outside privateRepos. Sync with: olivercode sync-hooks")
            unsynced += 1
            continue
        try:
            losses = [] if hooks_match else (repo_gates.hook_losses(root, templates_dir, is_private, HOOK_FILES)
                                             + repo_gates.stranded_hooks(root))
            losses += hand_changes(root, _incoming(oc_root, root, templates_dir, is_private))
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"  [FAIL] {name}: {exc}")
            failed_repos.append(name)
            continue
        if losses:
            print("\n".join(f"  [KEPT] {name}: {loss}" for loss in losses))
            print(f"  [KEPT] {name}: nothing was written or committed in {root}. docs/GATES.md (\"Kept hooks\") says how to keep a check")
            kept += 1
            continue
        line = f"  [OK] {name}: " + (f"{visibility}-variant hooks current" if hooks_match else f"{visibility}-variant hook synced, hooksPath set")
        if runner == "older":
            line += f", {RUNNER} updated"
        if unread:
            line += f" (public because {unread})"
        install = (lambda: None) if matches else (lambda: (_install_hook_pair(root, templates_dir, private_repo=is_private),
                                                          _remove_queue_block(root), _update_runner(oc_root, root)))
        if _sync_one(name, root, failed_repos, install, line, commit and not read_only, story, kept=(RUNNER,) if runner == "edited" else ()):
            current += matches
            updated += not matches
    if repo is None:
        _name_unsynced(oc_root, adopted)

    print(f"\n{updated} target(s) synced, {skipped} skipped" + (f", {current} already current" if current else "") + (f", {kept} kept" if kept else "")
          + (f", {unsynced} not synced" if unsynced else "") + (f", {len(failed_repos)} failed: {', '.join(failed_repos)}." if failed_repos else "."))
    return 1 if failed_repos else 0


class HookPlan(NamedTuple):
    """What the daily repair would update in one adopted repo: its hook files, its test runner copy and the variant its hooks take (#1645)."""
    hooks: bool
    runner: bool
    private: bool
    notes: list[str]  # what is left alone and why, one report line each

    @property
    def due(self) -> bool:
        return self.hooks or self.runner


def hook_plan(oc_root: Path, root: Path, listed: bool, templates: Path) -> HookPlan:
    """Read only: what the daily repair would update in one adopted repo. Nothing is updated where a check would go (docs/GATES.md,
    "Kept hooks"), where a hook file or the runner copy holds uncommitted work, where a path leads outside the repo, where the visibility
    cannot be read, or where the repo runs its own hooks folder. The notes name each of those that applies."""
    if _left_alone(root.name, root, listed):
        return HookPlan(False, False, False, [])
    visibility, unread = ("private", "") if listed else repo_visibility(_backlog_setup.origin_owner_name(root))
    if unread:
        return HookPlan(False, False, False, [f"{root.name}: its visibility cannot be read ({unread}), so its hooks and test runner are not updated"])
    private = visibility != "public"
    hooks =(bool(repo_gates.hook_problems(root, templates, private, committed=False)) or (root / ".githooks" / "pre-commit-private").exists()
             or _has_queue_block(root))
    runner = _runner_state(oc_root, root)
    notes = [f"{root.name}: {RUNNER} matches no shipped copy, so it is left unchanged"] if runner == "edited" else []
    if not hooks and runner != "older":
        return HookPlan(False, False, private, notes)
    dirty = [rel for rel, was in _hook_snapshot(root).items() if was["dirty"]]
    if dirty:
        return HookPlan(False, False, private, notes + [f"{root.name}: {', '.join(dirty)} holds uncommitted work, so its hooks and test runner are not updated"])
    try:
        losses = (repo_gates.hook_losses(root, templates, private, HOOK_FILES) + repo_gates.stranded_hooks(root)) if hooks else []
        losses += hand_changes(root, _incoming(oc_root, root, templates, private))  # uncommitted work returned above, so this finds links
    except (OSError, subprocess.CalledProcessError) as exc:
        return HookPlan(False, False, private, notes + [f"{root.name}: its hooks could not be read ({exc}), so they are not updated"])
    if losses:
        return HookPlan(False, False, private, notes + [f"{root.name}: {loss}" for loss in losses]
                        + [f"{root.name}: nothing was written or committed in {root}. docs/GATES.md (\"Kept hooks\") says how to keep a check"])
    return HookPlan(hooks, runner == "older", private, notes)


def _message(kind: str, ref: str, body: str) -> str:
    """The one commit message a sync or a repair writes for a managed copy: its subject cites REF, and BODY says why (#1897)."""
    return (f"Sync the managed {kind} from OliverCode ({ref})\n\n{body}\n\n"
            f"No test: managed {kind} copied from OliverCode\nSize: XS\n")


def _daily(kind: str, root: Path) -> str:
    return f"Daily maintenance copies OliverCode's current {kind} into {root.name}."


def repair_hooks(oc_root: Path, root: Path, plan: HookPlan, story: int, templates: Path) -> list[tuple[str, bool]]:
    """Write the hook files and the runner copy PLAN names, and commit each set alone, citing STORY. Nothing is pushed. A refused commit puts
    back every file it held and the repo's core.hooksPath, and the file's folder if the repair made it. Returns one (report line, committed)
    pair for each set (#1645)."""
    before = _hook_snapshot(root)
    done: list[tuple[str, bool]] = []
    if plan.hooks:
        hooks_path = gitfiles.out(root, "config", "--get", "core.hooksPath", timeout=60).strip()
        folder = (root / ".githooks").is_dir()
        rels = [rel for rel in before if rel != RUNNER]
        changed, said = [], "nothing to commit"
        try:
            _install_hook_pair(root, templates, private_repo=plan.private)
            _remove_queue_block(root)
            changed = [rel for rel in rels if _differs(root, rel, before[rel])]
            if changed:
                said = gitfiles.commit_changes(root, changed, _message("hook files", f"#{story}", _daily("hook files", root)))
        except (OSError, subprocess.CalledProcessError) as exc:
            changed, said = rels, f"not committed, a file could not be written ({exc})"
        if said.startswith("committed "):
            done.append((f"{root.name}: updated the hook files {', '.join(changed)} and {said}, citing #{story}. The commit waits to be pushed", True))
        elif changed:
            _put_back(root, before, rels)
            if hooks_path:
                gitfiles.run(root, "config", "core.hooksPath", hooks_path, timeout=60)
            else:
                gitfiles.run(root, "config", "--unset", "core.hooksPath", timeout=60)
            if not folder:
                with contextlib.suppress(OSError):  # only an empty folder: a kept file stops the removal
                    (root / ".githooks").rmdir()
            done.append((f"{root.name}: the hook files {said}, so the files are back as they were", False))
        else:
            done.append((f"{root.name}: its hook files already matched, and core.hooksPath is now .githooks", True))
    if plan.runner:
        try:
            (root / RUNNER).write_bytes((oc_root / RUNNER_SOURCE).read_bytes())
            said = gitfiles.commit_changes(root, [RUNNER], _message("test runner", f"#{story}", _daily("test runner", root)))
        except OSError as exc:
            said = f"not committed, the file could not be written ({exc})"
        if said.startswith("committed "):
            done.append((f"{root.name}: updated {RUNNER} and {said}, citing #{story}. The commit waits to be pushed", True))
        else:
            _put_back(root, before, [RUNNER])
            done.append((f"{root.name}: {RUNNER} {said}, so the file is back as it was", False))
    return done


def command_update(oc_root: Path | None = None, story: str | None = None) -> int:
    """Pull this checkout's tracking branch, re-run install, sync the hooks of OliverCode's private repos.

    The hook sync names each adopted repo outside privateRepos whose hooks or test runner differ and writes nothing in it.

    A dirty, mid-rebase or diverged checkout is refused before anything changes (update_state.py).

    Install runs on every update because a pull can add a skill or a Claude Code hook,
    and only install links those into ~/.claude; without it a second device kept the
    files of a new skill with no link to them. Install and sync-hooks run as new
    processes, so they use the code the pull just brought in, never the copy this
    process loaded before it.

    On a fork `origin` is the FORK, so this does not fetch upstream framework changes.
    Pulling those is a deliberate act with real merge consequences -- a fork carries local
    edits to CLAUDE.md, contracts, and templates, which is the whole point of forking -- so
    it is documented in docs/SETUP.md ("Staying current") and not automated here.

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


def _update(root: Path, story: str | None, at: list[str]) -> int:
    """The steps of command_update. Each names itself in at[0] as it starts."""
    stuck = update_state.problem(root)
    detached = update_state.detached(root)  # a steady copy on the stable tag has no branch to rewrite or pull (#1611)
    if not stuck and not detached and update_state.rewritten(root):  # origin replaced commits this checkout holds (#1032)
        saved = update_state.realign(root)
        if not saved:
            print("olivercode update changed nothing: could not save the old main to a backup branch and realign.")
            return 1
        print(f"origin's history was rewritten. The old main is saved on branch {saved[0]}, and this checkout now matches {saved[1]}.")
    if stuck:
        what, fix = stuck
        print(f"olivercode update changed nothing: {what}.")
        print(f"Fix: {fix}")
        return 1
    if detached:
        moved = update_state.move_to_stable(root)
        if not moved:
            print("olivercode update changed nothing: git could not check out the stable tag.")
            print(f"Fix: git -C {shlex.quote(str(root))} checkout --detach refs/tags/stable")
            return 1
        old, new = moved
        if old == new:
            print(f"olivercode update: this checkout is already on stable {update_state.version_label(root, new)}.")
        else:
            print(f"olivercode update: the stable tag moved from {update_state.version_label(root, old)} "
                  f"to {update_state.version_label(root, new)}.")
    else:
        at[0] = "pull"
        pull_code = subprocess.run(["git", "-C", str(root), "pull", "--ff-only"]).returncode
        if pull_code != 0:
            return pull_code
    launcher = [sys.executable, str(root / "scripts" / "olivercode")]
    at[0] = "install"
    install_code = subprocess.run([*launcher, "install"]).returncode
    at[0] = "sync-hooks"
    sync_code = subprocess.run([*launcher, "sync-hooks", *(["--commit", "--story", story] if story else [])],
                               env={**os.environ, FROM_UPDATE_ENV: "1"}).returncode
    if install_code:
        at[0] = "install"  # the first failure names the row
    return install_code or sync_code
