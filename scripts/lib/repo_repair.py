"""Daily repair of adopted repos: a clean fast-forward to the default branch, and one repair story for their setup gaps (#1643).

An adopted repo holds QUALITY_BASELINE.md and sits under repoRoot or in privateRepos. An archived repo, or one that belongs to another
device, is skipped. With fix, a checkout on its default branch with no edits and no commits of its own is fast-forwarded through
maintain.fast_forward; any other checkout is left as it is and the report says why. A repo with setup gaps (health_checks._file_gaps) gets
one repair story in Backlog under its errorEpic while that epic is open, and none while a story of that title is open. Nothing is queued
for the owner: a repo that stays unrepaired is named in the report and tried again on the next daily run.
"""

from __future__ import annotations

from pathlib import Path

from lib import gitfiles, intake, local_config, open_issues, placement, repo_state

STANDARDS_FILE = "QUALITY_BASELINE.md"
STEP = "repair"  # a REPORT_ONLY step in maintain: the report names it and no owner queue line asks about it
TITLE = "Repair the setup of {name}"


def _default_branch(path: Path) -> str:
    # shortcut: an unset origin/HEAD is read as main, so a repo whose default is master needs one set; upgrade when an adopted repo lacks origin/HEAD
    return gitfiles.out(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", timeout=60).strip().removeprefix("origin/") or "main"


def adopted(cfg) -> list[Path]:
    """Each adopted repo under repoRoot or in privateRepos, once. Archived and other-device repos are left out, and so is OliverCode's own checkout."""
    from lib import maintain
    found, seen = [], set()
    for path in [*local_config.private_repos().values(), *maintain._repos(cfg)]:
        key = path.resolve()
        if key in seen or key == local_config.OC_ROOT.resolve() or not (path / ".git").exists() or not (path / STANDARDS_FILE).is_file():
            continue
        seen.add(key)
        if repo_state.skipped(path.name, path) or placement.belongs_to_other_device(path.name, repo_state.origin(path)):
            continue
        found.append(path)
    return found


def _fast_forward(path: Path, fix: bool, problems: list) -> None:
    """Move a clean checkout on its default branch to origin's, or with no fix only say how far behind it is."""
    from lib import maintain
    branch = _default_branch(path)
    if fix:
        behind, state, moved = maintain.fast_forward(path, fetch=True, branch=branch)
    else:
        behind, state = maintain.main_checkout_lag(path, fetch=True, branch=branch)
        moved = False
    if not behind:
        return
    if state != "clean":
        problems.append(maintain.Problem(STEP, f"{path.name} is {behind} commit(s) behind origin/{branch} and {state}, so it was not updated"))
    elif moved:
        problems.append(maintain.Problem(STEP, f"{path.name} fast-forwarded {behind} commit(s) to origin/{branch}", fixable=True, fixed=True))
    else:
        problems.append(maintain.Problem(STEP, f"{path.name} is {behind} commit(s) behind origin/{branch} and clean", fixable=True))


def _body(path: Path, gaps: list[tuple[str, str, str]], epic: int) -> str:
    lines = [f"- {requirement}: {why}. Fix: `{fix}`" for requirement, why, fix in gaps]
    return (f"Daily maintenance finds {path} short of the repo standards in docs/CONTRACT.md, so its repair needs a story to cite:\n\n"
            + "\n".join(lines)
            + f"\n\nFit: make each fix above in {path} and commit it through that repo's own gates.\n\nEpic: #{epic}\nBlocked by: none.\nPriority: P2.\nSize: S\n")


def _file_repair(path: Path, fix: bool, problems: list) -> None:
    """File one repair story for the setup gaps, under the repo's open errorEpic. A missing epic is named by its config key."""
    from lib import health_checks
    from lib.local_config import OC_ROOT
    gaps = health_checks._file_gaps(path, OC_ROOT)
    if not gaps:
        return
    found = intake.epic_of(path, OC_ROOT) if intake.has_backlog_config(path) else None
    if not found or found[2] != "open":
        config = path / (intake.BACKLOG_CONFIG if (path / intake.BACKLOG_CONFIG).is_file() else intake.LOCAL_BACKLOG_CONFIG)
        problems.append(_problem(f"{path.name}: {len(gaps)} setup gap(s) and no open errorEpic to file a repair story under: "
                                         f"set the errorEpic key, to an open epic's issue number, in {config}"))
        return
    slug, epic, _ = found
    title = TITLE.format(name=path.name)
    opened = open_issues.fetch(slug)
    if opened is None:
        problems.append(_problem(f"{path.name}: the open issues of {slug} could not be read, so no repair story was filed", fixable=True))
    elif any(str(issue.get("title", "")).startswith(title) for issue in opened):
        problems.append(_problem(f"{path.name}: a repair story is already open, so none is filed"))
    elif not fix:
        problems.append(_problem(f"{path.name}: a repair story would be filed in Backlog (run with --fix)", fixable=True))
    else:
        number = intake.file_story(slug, path, title, _body(path, gaps, epic), intake.gh_api, status="Backlog")
        problems.append(_problem(f"{path.name}: filed repair story #{number} in Backlog" if number
                                         else f"{path.name}: the repair story could not be filed", fixable=True, fixed=bool(number)))


def _problem(text: str, fixable: bool = False, fixed: bool = False):
    from lib import maintain
    return maintain.Problem(STEP, text, fixable=fixable, fixed=fixed)


def check(cfg, fix: bool) -> list:
    """The daily repair of every adopted repo: its fast-forward, then its repair story. Each repo is reported as fixed or reported."""
    problems: list = []
    for path in adopted(cfg):
        _fast_forward(path, fix, problems)
        _file_repair(path, fix, problems)
    return problems
