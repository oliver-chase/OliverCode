"""Launcher command `health`: checks on this machine's setup, in the order they print."""

from __future__ import annotations

from pathlib import Path

from lib.health_checks import (
    _check_activation_links, _check_voice_copies, _check_placement_drift, _check_vault_skill_links, _check_clean_clone_suite, _check_state_folder,
    _check_temp_folder, _check_temporary_changes, _check_error_epic, _check_undeclared_kind, _check_git_identity, role_line,
)
from lib.health_checks import _check_health_settings as _check_install_settings  # adds the advice
from lib.health_chat import _check_auto_compact, _check_chat_start, _check_memory, _check_memory_link
from lib.health_machine import _check_long_claude, _check_pressure, _check_scheduled_jobs, _check_sleep
from lib.health_report import NOTHING, Tally, fail, info, ok, by_cause, section, warn
from lib.health_standards import _check_claude_hooks, _check_managed_hooks_only, _check_release_age, _check_standards, _check_worktree_hooks
from lib.health_topology import (
    _check_gh_auth, _check_gh_version, _check_oversized_tracked,
    _check_path_checkout, _check_python, _check_remotes_resolve,
)
from lib.local_config import OC_ROOT, claude_dir as _claude_dir
from lib.local_config import private_repos as _private_repos
from lib.local_config import skills_root as _skills_root
from lib import maintain, placement
from lib import repo_state as _repo_state


def spent_worktree_lines() -> list[str]:
    """One line per worktree that is clean with its commits on main, with the command that removes it (#712)."""
    ours = maintain.swept_repos(placement.config())
    return [f"spent worktree {w.path} is clean and its commits are on main. Remove it with `git -C {w.common} worktree remove {w.path}`; the daily job removes it"
            for w in placement.worktrees() if w.merged and not w.dirty | placement.sweeps(w, ours)]


def _check_checkouts(repos: list[Path]) -> Tally:
    """Each checkout whose lag behind main only the owner can clear."""
    from lib import main_checkout
    section("Checkouts and queues")
    return sum((warn(line) for repo in repos for line in main_checkout.drift(repo)), NOTHING)


def _check_placement() -> Tally:
    """Every repo, worktree and backup under repoRoot (lib/placement.py), and no spent worktree left over."""
    section("Placement (repoRoot)")
    stray = [fail(f"{f.kind} out of place: {f.path}. {f.fix}") for f in placement.findings()]
    total = sum(stray, NOTHING) if stray else ok("every repo, worktree and backup is under repoRoot")
    spent = [warn(line) for line in spent_worktree_lines()]
    return total + (sum(spent, NOTHING) if spent else ok("no spent worktrees wait for removal"))


def _check_policy_and_budget() -> Tally:
    """OliverCode's permission policy (each adopted repo's is a repo standard) and the context budget a session loads."""
    from lib import context_budget, policy
    section("Policy and context budget")
    if (OC_ROOT / policy.POLICY_FILE).is_file():
        total = ok("OliverCode has a permission policy")
    else:
        total = warn(f"OliverCode has no permission policy, so no command or path is limited. Run `olivercode policy init {OC_ROOT}` for the default")
    within, text = context_budget.report()  # a session in ~/Desktop/Claude: no repo CLAUDE.md is loaded (#1495)
    return total + (ok(text.splitlines()[0]) if within else fail(text))  # a failure names the largest files and the trim


def _check_schedules() -> Tally:
    """Scheduled tasks and launchd jobs: every path they name must exist, be tracked and name a live repo (lib/schedules.py)."""
    from lib import schedules
    section("Schedules")
    found, count = schedules.check()
    if not found:
        return ok(f"{count} scheduled tasks and launchd jobs name real tracked paths and ran without repeated interruptions")
    return sum(((fail if f.level == "FAIL" else warn)(f"{f.task}: {f.text}") for f in found), NOTHING)


def command_health(daily_run: bool = False, skip_settings: bool = False) -> int:
    """Run every check on this machine's setup and print one summary; 1 when a check failed. The daily run passes `daily_run`:
    maintain's own steps already report the memory pressure and the state folder, so health skips the pressure reading and names
    no command for the state folder. `skip_settings` leaves out the install settings check while a run builds (its gates and tests
    would take the builders' cores)."""
    print("OliverCode Health Check")
    print("=" * 40)
    info(role_line())
    private = _private_repos()

    total = NOTHING
    total += _check_python()
    total += _check_path_checkout(_claude_dir() / "CLAUDE.md")
    total += _check_gh_version()
    total += _check_gh_auth()
    total += _check_sleep()
    total += _check_claude_hooks(_claude_dir())
    total += _check_managed_hooks_only()
    total += _check_auto_compact(_claude_dir())
    total += _check_chat_start(_claude_dir())
    total += _check_scheduled_jobs()
    total += _check_checkouts([OC_ROOT, *private.values()])
    # Reads outside OC_ROOT warn and never fail when that context is absent, so a standalone clone stays healthy.
    total += _check_placement_drift(OC_ROOT)
    total += _check_placement()
    total += _check_worktree_hooks()
    total += _check_release_age()
    total += _check_policy_and_budget()

    section("Memory, standards and state")
    total += _check_memory(OC_ROOT)
    total += _check_memory_link(OC_ROOT)
    total += _check_clean_clone_suite()
    if not skip_settings:
        total += _check_install_settings()
    total += _check_git_identity()
    total += by_cause(_check_error_epic([(OC_ROOT.name, OC_ROOT), *private.items()]))
    total += _check_undeclared_kind([(OC_ROOT.name, OC_ROOT), *private.items()])
    total += by_cause(_check_standards(OC_ROOT, private))
    total += _check_state_folder(hint=not daily_run)
    total += _check_temp_folder()
    total += _check_temporary_changes()

    section("Activation links")
    total += _check_activation_links(_claude_dir())
    total += _check_vault_skill_links(_skills_root(), OC_ROOT / "skills")
    total += _check_voice_copies(OC_ROOT, _claude_dir() / "skills")

    total += _check_schedules()
    total += _check_long_claude()
    if not daily_run:  # check_memory reads the same pressure in the daily run, once
        total += _check_pressure()

    repos = [(n, p) for n, p in private.items() if (p / ".git").exists() and not _repo_state.skipped(n, p)]
    repos.append((OC_ROOT.name, OC_ROOT))
    total += _check_oversized_tracked(repos)
    total += _check_remotes_resolve(repos)

    print(f"\n{'=' * 40}")
    print(total.summary())
    return 1 if total.failed else 0
