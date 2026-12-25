"""Launcher commands that act on the repos that run OliverCode's hooks: backlog-setup and sync-hooks. The update command is in update_state.py."""

from __future__ import annotations

import contextlib
import io
import subprocess
from pathlib import Path

from lib import backlog_setup as _backlog_setup
from lib import gitfiles, placement, repo_gates
from lib import repo_state as _repo_state
from lib.cli import require_dir, take_flag, take_value
from lib.gitfiles import commit_after, commit_changes
from lib.local_config import OC_ROOT
from lib.local_config import from_update as _from_update
from lib.local_config import load_local as _load_local
from lib.local_config import private_repos as _private_repos
from lib.local_config import setting


def command_backlog_setup(argv: list[str]) -> int:
    """`olivercode backlog-setup [DIR] [--apply [--commit --story REF]]`: see lib/backlog_setup.py and docs/SETUP.md."""
    apply, rest = take_flag(argv, "--apply")
    commit, rest = take_flag(rest, "--commit")
    bare = "--story" in rest
    story, rest = take_value(rest, "--story")
    restore = "--restore" in rest
    snapshot, rest = take_value(rest, "--restore")
    if (bare and story is None) or (restore and not (apply and snapshot and not commit)) or len(rest) > 1 or (rest and rest[0].startswith("-")) or (commit and not (apply and story)):
        print("Usage: olivercode backlog-setup [DIR] [--apply [--commit --story REF | --restore SNAPSHOT_FILE]]")
        return 1
    target = Path(rest[0] if rest else ".").expanduser()
    if target.is_dir() and _repo_state.skipped(target.resolve().name, target):
        return 0
    if not require_dir(target):
        return 1
    if not commit:
        return _backlog_setup.run_setup(target, apply, _backlog_setup.Api(), OC_ROOT, restore=Path(snapshot) if snapshot else None)
    code: list[int] = []
    result = commit_after(target.resolve(), lambda: code.append(_backlog_setup.run_setup(target, apply, _backlog_setup.Api(), OC_ROOT)),
                          f"Set up the board config and hooks with backlog-setup ({gitfiles.story_ref(story)})", "The repo's backlog config and commit-msg hook now match the board.")
    print(f"  [COMMIT] {target.resolve().name}: {result}")
    return code[0] if code else 1


def _commit_synced(name: str, repo_path: Path, before: dict, story: str, kept: tuple[str, ...] = ()) -> None:
    """Commit the files sync changed in one repo, by explicit path, and print one line about it.

    Never pushes and never skips the repo's own hooks: a refusal is reported and the paths are unstaged. A path in KEPT is one sync
    leaves as it is, such as an edited test runner, so uncommitted work there is the owner's and is never committed (#1645)."""
    def say(text: str) -> None:
        print(f"  [COMMIT] {name}: {text}")

    state = _repo_state.archived(repo_path)
    if state:
        return say(f"not committed, {state} on GitHub")
    if gitfiles.run(repo_path, "rev-parse", "-q", "--verify", "HEAD").returncode != 0:
        return say("not committed, the repo has no commits")
    changed, already = [], []
    foreign = []  # uncommitted edits that sync overwrote, so they were not the template (#1032)
    for rel, was in before.items():
        path = repo_path / rel
        differs = repo_gates.differs(repo_path, rel, was)
        deleted = was["dirty"] and was["data"] is None  # the owner deleted it to accept the new hook (docs/GATES.md, "Kept hooks")
        if (differs and was["dirty"] and not deleted) or (rel in kept and was["dirty"]):
            foreign.append(rel)
        elif differs:
            changed.append(rel)
        elif was["dirty"] and (path.is_file() or (deleted and rel == ".githooks/pre-commit-private")):
            already.append(rel)  # uncommitted but already what sync leaves there, so commit it
    if foreign:  # put the owner's edits back, so a re-run asks again instead of committing the template over them
        repo_gates.put_back(repo_path, before, [rel for rel in foreign if repo_gates.differs(repo_path, rel, before[rel])])  # an untouched file is never rewritten
        return say(f"not committed, {', '.join(foreign)} already had uncommitted changes that are not the template, so they are kept as they were. "
                   "Tell me whether those edits are yours, then commit or discard them and re-run")
    changed += already
    if not changed:
        return say("nothing to commit")
    kind = " and ".join((["hook files"] if changed != [repo_gates.RUNNER] else []) + (["test runner"] if repo_gates.RUNNER in changed else []))
    say(commit_changes(repo_path, changed, repo_gates.message(kind, story, f"This repo now matches OliverCode's current copy of its {kind}.")))


def _hold(name: str, root: Path, why: str) -> None:
    """Queue the one decision for an included repo whose hooks update keeps: nothing is written in it."""
    from lib import maintain
    maintain._queue_decision(f"maintain sync-hooks: {name}: {why} in {root}, so update wrote nothing there")


def command_sync_hooks(oc_root: Path, commit: bool = False, story: str | None = None, repo: str | None = None) -> int:
    """Converge hooks + core.hooksPath in every private repo and every adopted one (OliverCode itself is not walked).

    A repo that holds scripts/smoke_runner.py gets OliverCode's current copy when its copy is an earlier shipped version, and a copy
    that matches no shipped version is left and named (#1645). A repo without the file is given none.

    An adopted repo is a checkout under repoRoot that holds QUALITY_BASELINE.md. It needs no list entry. Every repo gets the PII scan
    unless HEAD's docs/PII-GATE.json tags it private only with a reason and GitHub does not report it public (repo_gates.hook_variant).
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
    from_update = _from_update()
    updated = current = skipped = unsynced = kept = 0
    failed_repos: list[str] = []
    refused = False
    adopted: list[Path] = []

    private = _private_repos()
    listed_paths = {root.resolve() for root in private.values()}
    repair = bool(setting("repairIncluded"))
    quiet = from_update and repo is not None and repair  # update's sync of one included repo prints nothing unless it fails
    say = (lambda *_: None) if quiet else print
    excluded = set(_load_local().get("excludedRepos", []))  # the owner's `olivercode repos` answer: left out with no line printed (#3315)
    targets = [(name, root, True) for name, root in private.items()]
    targets += [(root.name, root, False) for root in _repo_state.repos_under_root(placement.config().root, oc_root)
                if root.resolve() not in listed_paths and root.name not in excluded]
    if repo is not None:
        named = Path(repo).expanduser().resolve()
        top = gitfiles.run(named, "rev-parse", "--show-toplevel").stdout.strip() if named.is_dir() else ""
        main = _repo_state.main_checkout(named) if top and Path(top).resolve() == named else None
        # a linked worktree of a target checkout is synced in place of that checkout
        targets = [(n, named if r.resolve() == main else r, listed) for n, r, listed in targets
                   if r.resolve() == named or r.resolve() == main]
        if not targets:
            print(f"  [SKIP] {repo}: sync-hooks reaches only privateRepos entries and checkouts under repoRoot, and this path is "
                  "neither, so nothing was written")
            return 1
    for name, root, listed in targets:
        why = repo_gates.left_alone(name, root, listed, repo is not None)
        if not listed and (root / "QUALITY_BASELINE.md").is_file():
            adopted.append(root)
        if why:
            say(f"  [SKIP] {name}: {why}")
            refused = repo is not None
        if why or _repo_state.skipped(name, root):
            skipped += 1
            continue
        is_private, reason, public = repo_gates.hook_variant(root)
        hooks_match = not repo_gates.hooks_differ(root, templates_dir, is_private)
        runner = repo_gates.runner_state(oc_root, root)
        if runner == "edited":
            say(f"  [NOT SYNCED] {name}: {repo_gates.RUNNER} in {root} matches no shipped copy, so it is left unchanged")
        matches = hooks_match and runner != "older"
        solo = quiet and not listed
        read_only = from_update and not listed and not solo
        if read_only and not matches and repair:
            continue  # the included repos each get their own sync, and every other one is left unmentioned
        if read_only and not matches:
            differ = ([] if hooks_match else ["the hooks"]) + ([repo_gates.RUNNER] if runner == "older" else [])
            print(f"  [NOT SYNCED] {name}: {' and '.join(differ)} in {root} differ{'s' if differ == [repo_gates.RUNNER] else ''}, "
                  "and update writes into no repo outside privateRepos. Sync with: olivercode sync-hooks")
            unsynced += 1
            continue
        if solo and not matches and (dirty := gitfiles.changed_paths(root, ".githooks", repo_gates.RUNNER)):
            _hold(name, root, f"{', '.join(dirty)} holds uncommitted edits")
            continue
        try:
            losses = [] if hooks_match else (repo_gates.hook_losses(root, templates_dir, is_private, repo_gates.HOOK_FILES)
                                             + repo_gates.stranded_hooks(root))
            losses += repo_gates.hand_changes(root, repo_gates.incoming_bytes(oc_root, root, templates_dir, is_private))
            if losses and solo:
                _hold(name, root, "; ".join(losses))
                continue
            if losses:
                print("\n".join(f"  [KEPT] {name}: {loss}" for loss in losses))
                print(f"  [KEPT] {name}: nothing was written or committed in {root}. docs/GATES.md (\"Kept hooks\") says how to keep a check")
                kept += 1
                continue
            tag = f"private only: {reason}" if is_private else "PII free"
            line = f"  [OK] {name}: " + (f"hooks current ({tag})" if hooks_match else f"hook synced ({tag}), hooksPath set")
            if runner == "older":
                line += f", {repo_gates.RUNNER} updated"
            if public:
                line += " (tagged private only, but GitHub reports it public, so the PII scan is on)"
            scan_on = not matches and not is_private and repo_gates.lacks_pii_scan(root)
            before = repo_gates.hook_snapshot(root) if commit and not read_only else {}
            retired = [] if hooks_match else repo_gates.retired_checks(root)
            if not matches:
                repo_gates.install_hook_pair(root, templates_dir, private_only=is_private)
                repo_gates.update_runner(oc_root, root)
            say(line)
            if scan_on:
                say(f'  [NOTE] {name}: the PII scan is now on. To keep it off, add "privateOnly" with a reason to docs/PII-GATE.json and commit it')
            for check in retired:
                say(f'  [OK] {name}: removed the retired check "{check}"')
            if commit and not read_only:
                with contextlib.redirect_stdout(io.StringIO()) as said:
                    _commit_synced(name, root, before, story, kept=(repo_gates.RUNNER,) if runner == "edited" else ())
                if not (quiet and said.getvalue().split(": ", 1)[-1].startswith("committed ")):  # a refusal is never silent
                    print(said.getvalue(), end="")
            current += matches
            updated += not matches
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"  [FAIL] {name}: {exc}")
            failed_repos.append(name)

    say(f"\n{updated} target(s) synced, {skipped} skipped" + (f", {current} already current" if current else "") + (f", {kept} kept" if kept else "")
          + (f", {unsynced} not synced" if unsynced else "") + (f", {len(failed_repos)} failed: {', '.join(failed_repos)}." if failed_repos else "."))
    return 1 if failed_repos or refused else 0


