"""Daily repair of adopted repos: a clean fast-forward to the default branch, one repair story for their setup gaps (#1643), the repair
of their managed files, permission policy and ignore rules (#1644) and the update of their hook files and test runner copy (#1645).

An adopted repo holds QUALITY_BASELINE.md or docs/backlog-config.json and sits under repoRoot or in privateRepos. An archived repo, or one that belongs to another
device, is skipped. With fix, a checkout on its default branch with no edits and no commits of its own is fast-forwarded; any other
checkout is left as it is and the report says why. A checkout whose incoming hook files would drop a check, or cannot be compared,
stays where it is too and gets no commit, and the report names the command that accepts the change (#1724). A repo with setup gaps
(health_standards.file_gaps) gets one repair story in Ready under its errorEpic, and none while a story of that title is open. A gap
whose fix deletes a branch, or whose files hold uncommitted work, files no story and asks the owner once. A
recorded contract exception leaves its gap out of both the story and the repair.

With fix, a checkout level with its remote then gets each missing managed file, each managed file equal to an earlier shipped copy, a
missing permission policy and the missing ignore lines, in one commit of those paths that cites the repair story. Nothing is repaired where
one of those paths holds uncommitted work or while an earlier repair commit waits to be pushed, and a refused commit puts the files back.

Then its hook files and its test runner copy are updated by repo_gates.repair_hooks, in one commit of the hook files and one of the runner
copy, each citing the repair story, when repo_gates.hook_plan finds that no check would go. The hook update counts as a setup gap, so it
files the story too. Nothing is updated where a check would go, where the files hold uncommitted work or lead outside the repo, where the
visibility cannot be read or where the repo runs its own hooks folder, and the report says why.
The daily job passes fix only when dailyRepoChanges is true (#1832).
The repair never pushes. Nothing is queued for the owner: a repo that stays unrepaired is named in the report and tried again on the next
daily run.
"""

from __future__ import annotations

import shlex
import tempfile
from pathlib import Path
from typing import Callable

from lib import backlog_setup, board_api, gitfiles, local_config, open_issues, placement, repo_gates, repo_state

STANDARDS_FILE = "QUALITY_BASELINE.md"
STEP = "repair"  # a REPORT_ONLY step in maintain: the report names it and no owner queue line asks about it
TITLE = "Repair the setup of {name}"
LINE = "- {0.requirement}: {0.why}. Fix: `{0.fix}`"  # one gap in a repair story's body
REPAIRED = ("managed-files", "permission-policy", "ignore")  # the requirements of docs/CONTRACT.md that repair themselves
SUBJECT = "Repair the setup files from OliverCode"  # begins each repair commit, which is how a waiting one is found


def handles(health_failure: str) -> bool:
    """True when a health failure line, "<repo>: <requirement>: ...", names a gap the daily repair handles."""
    parts = health_failure.split(": ", 2)
    return len(parts) == 3 and parts[1] in REPAIRED


def adopted(cfg) -> list[Path]:
    """Each adopted repo (QUALITY_BASELINE.md or a backlog config) under repoRoot or in privateRepos, once. Archived and other-device repos are left out, and so is OliverCode's own checkout."""
    found, seen = [], set()
    for path in [*local_config.private_repos().values(), *repo_state.fleet_repos(cfg.root)]:
        key = path.resolve()
        if key in seen or key == local_config.OC_ROOT.resolve() or not (path / ".git").exists() or not (path / STANDARDS_FILE).is_file() and not local_config.has_backlog_config(path):
            continue
        seen.add(key)
        if repo_state.skipped(path.name, path) or placement.belongs_to_other_device(path.name, repo_state.origin(path)):
            continue
        found.append(path)
    return found


def _compare(path: Path, target: str, name: str, modes: tuple[str, ...]) -> list[str]:
    """What repo_gates.hook_losses says of the hook NAME under .githooks against the file TARGET replaces it with. Raises OSError when
    that file cannot be read or its mode is not in MODES."""
    other = "pre-commit" if name.startswith("pre-commit") else name  # the file hook_losses compares NAME with
    entry = gitfiles.run(path, "ls-tree", target, "--", f".githooks/{other}", timeout=60).stdout.split()
    if not entry or entry[0] not in modes:
        raise OSError(f"the incoming .githooks/{other} is missing, a link or not executable")
    blob = gitfiles.run(path, "cat-file", "blob", entry[2], timeout=60, text=False)
    if blob.returncode:
        raise OSError(f"the incoming .githooks/{other} cannot be read")
    with tempfile.TemporaryDirectory() as folder:
        (Path(folder) / Path(other).name).write_bytes(blob.stdout)
        return repo_gates.hook_losses(path, Path(folder), False, (name,))


def _incoming_losses(path: Path, target: str) -> list[str]:
    """One line for each check that moving the checkout to TARGET would drop, and for each hook file that cannot be compared (#1724)."""
    changes = gitfiles.run(path, "diff-tree", "-r", "-z", "--no-renames", "HEAD", target, "--", ".githooks", timeout=60)
    if changes.returncode:
        return [f"the incoming hook files cannot be compared ({changes.stderr.strip()[:200]})"]
    losses = []
    fields = changes.stdout.split("\0")
    for meta, file in zip(fields[::2], fields[1::2]):
        old, new, _, _, status = meta.lstrip(":").split()
        private = status == "D" and file == ".githooks/pre-commit-private"  # a leftover that pre-commit replaces
        if status == "A":
            continue
        if status == "D" and not private:
            losses.append(f"{file} would be removed")
        elif new == "120000":
            losses.append(f"{file} would become a link or point elsewhere, so it cannot be compared")
        else:
            if new == "100644" and old != new:
                losses.append(f"{file} would stop being executable, so git would skip it")
            try:
                found = _compare(path, target, file.removeprefix(".githooks/"), ("100755",) if private else ("100755", "100644"))
                losses += [line.split(". To accept ")[0] for line in found]
            except OSError as error:
                losses.append(f"{file} cannot be compared ({error})")
    return list(dict.fromkeys(losses))


def _fast_forward(path: Path, fix: bool, problems: list) -> bool:
    """Move a clean checkout on its default branch to origin's, or with no fix only say how far behind it is. True when it is held
    because the incoming hooks would drop a check or cannot be compared."""
    branch = gitfiles.default_branch(path)
    behind, state = repo_state.main_checkout_lag(path, fetch=True, branch=branch)
    if not behind:
        return False
    lag = f"{path.name} is {behind} commit(s) behind origin/{branch}"
    if state != "clean":
        problems.append(_problem(f"{lag} and {state}, so it was not updated"))
        return False
    target = gitfiles.out(path, "rev-parse", f"origin/{branch}", timeout=60).strip()  # what is compared is what is merged
    losses = _incoming_losses(path, target)
    accept = f"To accept it, run `git -C {shlex.quote(str(path))} pull --ff-only`"
    problems.extend(_problem(f"{lag} and was not updated: {loss}. {accept}") for loss in losses)
    if losses:
        return True
    if fix and gitfiles.run(path, "merge", "-q", "--ff-only", target, timeout=60).returncode == 0:
        problems.append(_problem(f"{path.name} fast-forwarded {behind} commit(s) to origin/{branch}", fixable=True, fixed=True))
    else:
        problems.append(_problem(f"{lag} and clean", fixable=True))
    return False


def _body(path: Path, gaps: list, epic: int) -> str:
    lines = [LINE.format(gap) for gap in gaps]
    return (f"Daily maintenance finds {path} short of the repo standards in docs/CONTRACT.md, so its repair needs a story to cite:\n\n"
            + "\n".join(lines)
            + f"\n\nFit: make each fix above in {path} and commit it through that repo's own gates.\n\nEpic: #{epic}\nBlocked by: none.\nPriority: P2.\nSize: S\n")


HOOK_PATHS = (".githooks", repo_gates.RUNNER)  # what `olivercode sync-hooks` rewrites


def _owner_only(path: Path, gap) -> str:
    """Why the fix of GAP is the owner's, or "" when it deletes nothing and overwrites no uncommitted edit."""
    if gap.requirement == "branches":
        return "its fix deletes a branch"
    dirty = gitfiles.changed_paths(path, *(gap.paths or (HOOK_PATHS if gap.requirement == "hooks" else ())))
    return f"{', '.join(dirty)} holds uncommitted work" if dirty else ""


def _file_repair(path: Path, gaps: list, fix: bool, problems: list, each=False) -> int | None:
    """File one repair story for the setup gaps, under the repo's errorEpic, and return the number of the filed or already open one.
    A missing epic is named by its config key, a refusal by its reason. EACH files unheld gaps."""
    mine = {gap.requirement: why for gap in gaps if (why := _owner_only(path, gap))}
    if mine:
        gaps = [gap for gap in gaps if gap.requirement not in mine]
        problems.append(repo_state.Problem("setup", f"{path.name}: no repair story is filed for {'; '.join(f'{r} ({w})' for r, w in mine.items())}"))
    if not gaps:
        return None
    asked: dict = {}
    found = (board_api.epic_of(path, local_config.OC_ROOT, asked=asked)
             if local_config.has_backlog_config(path) else None)
    if found and found[2] == "refused":
        problems.append(_problem(f"{path.name}: {len(gaps)} setup gap(s) and no repair story is filed: {asked[found[0], path]}"))
        return None
    if not found and local_config.has_backlog_config(path) and fix:
        notes: list[str] = []
        made = backlog_setup.ensure_error_epic(path, backlog_setup.Api(), notes.append)
        found = (*made, "open") if made else None
        problems += [_problem(f"{path.name}: {note}") for note in notes]
        if made:
            problems.append(_problem(f"{path.name}: errorEpic #{made[1]} written to its backlog config", fixable=True, fixed=True))
    if not found or found[2] not in ("open", "closed"):
        config = path / (local_config.BACKLOG_CONFIG if (path / local_config.BACKLOG_CONFIG).is_file() else local_config.LOCAL_BACKLOG_CONFIG)
        problems.append(_problem(f"{path.name}: {len(gaps)} setup gap(s) and no errorEpic to file a repair story under: "
                                         f"set the errorEpic key, to an epic's issue number, in {config}"))
        return None
    slug, epic = found[:2]
    title = TITLE.format(name=path.name)
    opened = open_issues.fetch(slug)
    waiting = [issue for issue in opened or [] if str(issue.get("title", "")).startswith(title)]
    held = "".join(str(issue.get("body")) for issue in waiting)
    new = [gap for gap in gaps if LINE.format(gap) not in held] if each or not waiting else []
    if opened is None:
        problems.append(_problem(f"{path.name}: the open issues of {slug} could not be read, so no repair story was filed", fixable=True))
    elif not new:
        problems.append(_problem(f"{path.name}: a repair story is already open, so none is filed"))
        return waiting[0].get("number")
    elif not fix:
        problems.append(_problem(f"{path.name}: a repair story would be filed in Ready (run with --fix)", fixable=True))
    else:
        number = board_api.file_story(slug, path, title, _body(path, new, epic),
                                      board_api.gh_api, status="Ready")
        problems.append(_problem(f"{path.name}: filed repair story #{number} in Ready" if number
                                         else f"{path.name}: the repair story could not be filed", fixable=True, fixed=bool(number)))
        return number
    return None


def _plain(repo: Path, rel: str) -> bool:
    """True when writing REL changes a file of the repo itself: it is no link and no folder, and its folder does not lead outside."""
    target = repo / rel
    return not target.is_symlink() and (target.is_file() or not target.exists()) and target.parent.resolve().is_relative_to(repo.resolve())


def _append(target: Path, lines: tuple[str, ...]) -> None:
    with target.open("ab") as handle:
        handle.write(("\n" + "\n".join(lines) + "\n").encode())


def _plan(repo: Path, gaps: list) -> tuple[dict[str, Callable], list[str]]:
    """(the write that repairs each path, the managed files that stay because they match no shipped copy or are not plain files)."""
    from lib import policy
    writes, kept = {}, []
    for gap in gaps:
        if gap.requirement == "managed-files":
            for rel, source in zip(gap.paths, gap.needs):
                target = repo / rel
                if _plain(repo, rel) and (not target.exists() or gitfiles.shipped(local_config.OC_ROOT, source, target)):
                    writes[rel] = lambda target=target, source=source: target.write_bytes((local_config.OC_ROOT / source).read_bytes())
                else:
                    kept.append(rel)
        elif gap.requirement == "permission-policy" and _plain(repo, policy.POLICY_FILE):
            writes[policy.POLICY_FILE] = lambda: policy.write_default(repo)
        elif gap.requirement == "ignore" and _plain(repo, ".gitignore"):
            writes[".gitignore"] = lambda lines=gap.needs: _append(repo / ".gitignore", lines)
    return writes, kept


def _commit(repo: Path, writes: dict[str, Callable], story: int) -> str:
    """Write the repair and commit those paths alone. Returns what commit_changes says, and puts the files back unless it committed."""
    targets = [repo / rel for rel in writes]
    before = {target: target.read_bytes() if target.is_file() else None for target in targets}
    new_folders = {folder for target in targets for folder in target.parents if folder.is_relative_to(repo) and not folder.exists()}
    message = f"{SUBJECT} (#{story})\n\nDaily maintenance repairs {', '.join(writes)}.\n\nSize: XS\n"
    said = "not committed"
    try:
        for target, write in zip(targets, writes.values()):
            target.parent.mkdir(parents=True, exist_ok=True)
            write()
        said = gitfiles.commit_changes(repo, list(writes), message)
    except OSError as error:
        said = f"not committed, a file could not be written ({error})"
    finally:
        if not said.startswith("committed "):
            for target, data in before.items():
                if data is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_bytes(data)
            for folder in sorted(new_folders, key=lambda f: len(f.parts), reverse=True):
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
    return said


def _blocked(path: Path, branch: str, paths: list[str]) -> str:
    """Why the repair of PATHS must wait, or "" when the checkout is level with its remote and none of them holds uncommitted work."""
    if gitfiles.out(path, "rev-parse", "--abbrev-ref", "HEAD", timeout=60).strip() != branch:
        return f"the checkout is off {branch}"
    if gitfiles.out(path, "rev-list", "--left-right", "--count", f"HEAD...origin/{branch}", timeout=60).split() != ["0", "0"]:
        return f"{branch} is not level with origin/{branch}"
    dirty = gitfiles.changed_paths(path, *paths)
    return f"{', '.join(dirty)} holds uncommitted work" if dirty else ""


def _repair(path: Path, gaps: list, story: int | None, fix: bool, problems: list) -> None:
    """Repair the managed files, permission policy and ignore rules the repo misses, in one local commit that cites STORY."""
    branch = gitfiles.default_branch(path)
    writes, kept = _plan(path, gaps)
    if kept:
        problems.append(_problem(f"{path.name}: {', '.join(kept)} matches no shipped copy, so it stays, since it may hold a check the repo runs"))
    waiting = gitfiles.out(path, "log", "--format=%h", f"--grep=^{SUBJECT} (#", f"origin/{branch}..{branch}", timeout=60).split()
    if waiting:
        problems.append(_problem(f"{path.name}: repair commit {', '.join(waiting)} waits to be pushed, so no second one is made"))
        return
    if not writes:
        return
    names = ", ".join(writes)
    why = _blocked(path, branch, list(writes))
    if not why and fix and not story:
        why = "there is no repair story to cite"
    if why:
        problems.append(_problem(f"{path.name}: {names} not repaired, because {why}"))
    elif not fix:
        problems.append(_problem(f"{path.name}: {names} would be repaired and committed (run with --fix)", fixable=True))
    else:
        said = _commit(path, writes, story)
        done = said.startswith("committed ")
        text = (f"{path.name}: repaired {names} and {said}, citing #{story}. The commit waits to be pushed" if done
                else f"{path.name}: {names} {said}, so the files are back as they were")
        problems.append(_problem(text, fixable=True, fixed=done))


def _hooks(path: Path, plan, story: int | None, fix: bool, problems: list, templates: Path) -> None:
    """Update the hook files and test runner copy the plan names, citing the repair story, or report why they are left (#1645)."""
    problems.extend(_problem(note) for note in plan.notes)
    if not plan.due:
        return
    what = ", ".join((["hook files"] if plan.hooks else []) + ([repo_gates.RUNNER] if plan.runner else []))
    if not fix:
        problems.append(_problem(f"{path.name}: {what} would be updated and committed (run with --fix)", fixable=True))
    elif not story:
        problems.append(_problem(f"{path.name}: {what} not updated, because there is no repair story to cite"))
    else:
        problems.extend(_problem(text, fixable=True, fixed=done) for text, done in repo_gates.repair_hooks(local_config.OC_ROOT, path, plan, story, templates))


def _problem(text: str, fixable: bool = False, fixed: bool = False):
    return repo_state.Problem(STEP, text, fixable=fixable, fixed=fixed)


def check(cfg, fix: bool) -> list:
    """The daily repair of every adopted repo: its fast-forward, its repair story, its setup files, then its hook files and runner copy.
    Each repo is reported as fixed or reported."""
    from lib import health_standards
    problems: list = []
    listed = {path.resolve() for path in local_config.private_repos().values()}
    templates = repo_gates.hook_templates(local_config.OC_ROOT)  # built once for the run, not once per repo (#1897)
    for path in adopted(cfg):
        held = _fast_forward(path, fix, problems)
        granted = health_standards.contract_exceptions(path)  # the setup gaps without skipped checks and those with an unexpired exception
        gaps = [gap for gap in health_standards.file_gaps(path, local_config.OC_ROOT) if not gap.warn and gap.requirement not in granted]
        plan = repo_gates.hook_plan(local_config.OC_ROOT, path, path.resolve() in listed, templates)
        if plan.due:
            gaps.append(health_standards.Gap("hooks", "the hook files or test runner differ from OliverCode's current copies", "olivercode sync-hooks", ()))
        story = _file_repair(path, gaps, fix, problems)
        if not held:  # a commit would stop the accepting pull from fast-forwarding
            _repair(path, gaps, story, fix, problems)
            _hooks(path, plan, story, fix, problems, templates)
    return problems
