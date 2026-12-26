"""Launcher command `health`: checks on this machine's setup, in the order they print."""

from __future__ import annotations

import json
import os
from pathlib import Path

from lib.health_checks import (
    _check_activation_links, _check_voice_copies, _check_state_folder, _check_owner_files,
    _check_temp_folder, _check_error_epic, _check_git_identity, role_line,
)
from lib.health_checks import _check_install_settings
from lib.health_chat import _check_auto_compact, _check_memory, _check_memory_link
from lib.health_machine import _check_long_claude, _check_pressure, _check_scheduled_jobs, _check_sleep
from lib.health_report import Section, print_report, row
from lib.repo_state import Problem
from lib.health_standards import _check_claude_hooks, _check_managed_hooks_only, _check_release_age, _check_standards, _check_worktree_hooks
from lib.health_topology import (
    _check_branch_rules, _check_claude_auth, _check_gh_auth, _check_gh_version,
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
    return [f"spent worktree {w.path} is clean and its commits are on main. Remove it with `olivercode clean --apply`; the daily job removes it"
            for w in placement.worktrees() if w.merged and not w.dirty | placement.sweeps(w, ours)]


def _check_checkouts(repos: list[Path]) -> list[Problem]:
    """Each checkout whose lag behind main only the owner can clear."""
    from lib import main_checkout
    return [row("WARN", line) for repo in repos for line in main_checkout.drift(repo)]


def _check_placement() -> list[Problem]:
    """Every repo, worktree and backup under repoRoot (lib/placement.py), and no spent worktree left over."""
    stray = [row("FAIL", f"{f.kind} out of place: {f.path}. {f.fix}") for f in placement.findings()]
    spent = [row("WARN", line) for line in spent_worktree_lines()]
    return (stray or [row("OK", "every repo, worktree and backup is under repoRoot")]) + (spent or [row("OK", "no spent worktrees wait for removal")])


def _check_policy_and_budget() -> list[Problem]:
    """OliverCode's permission policy (each adopted repo's is a repo standard) and the context budget a session loads."""
    from lib import context_budget, policy
    if (OC_ROOT / policy.POLICY_FILE).is_file():
        found = [row("OK", "OliverCode has a permission policy")]
    else:
        found = [row("WARN", f"OliverCode has no permission policy, so no command or path is limited. Run `olivercode policy init {OC_ROOT}` for the default")]
    within, text = context_budget.report()  # a session in ~/Desktop/Claude: no repo CLAUDE.md is loaded (#1495)
    return found + [row("OK", text.splitlines()[0]) if within else row("FAIL", text)]  # a failure names the largest files and the trim


def sessions_dir() -> Path:
    return Path(os.environ.get("OLIVERCODE_SESSIONS_DIR") or Path.home() / "Library" / "Application Support" / "Claude" / "claude-code-sessions")


def _missing_starts() -> list[Problem]:
    """A FAIL for each enabled recurring task whose start folder (`cwd`) is not a folder. The app keeps scheduled-tasks.json beside the session files (#3521)."""
    out: list[Problem] = []
    for f in sessions_dir().glob("*/*/scheduled-tasks.json"):
        try:
            tasks = json.loads(f.read_text(encoding="utf-8")).get("scheduledTasks", [])
        except (OSError, ValueError, AttributeError):
            continue
        for t in tasks:
            cwd = t.get("cwd") or ""
            if t.get("enabled") and t.get("cronExpression") and cwd and not Path(cwd).is_dir():
                out.append(row("FAIL", f"{t.get('displayName') or t.get('id', '?')}: its start folder {cwd} is missing; choose a folder with Edit on the task's page"))
    return out


def _check_schedules() -> list[Problem]:
    """Each enabled recurring scheduled task must start in a folder that exists."""
    return _missing_starts() or [row("OK", "every recurring scheduled task has a start folder")]


def health_results(daily_run: bool = False, skip_settings: bool = False) -> list[Section]:
    """Every check's results under its section title, in the order they print. The daily run passes `daily_run`:
    maintain's own steps already report the memory pressure and the state folder, so health skips the pressure reading and names
    no command for the state folder. `skip_settings` leaves out the install settings check while a run builds (its gates and tests
    would take the builders' cores)."""
    private = _private_repos()
    repos = [(OC_ROOT.name, OC_ROOT), *private.items()]
    scanned = [(n, p) for n, p in private.items() if (p / ".git").exists() and not _repo_state.skipped(n, p)]
    scanned.append((OC_ROOT.name, OC_ROOT))
    return [
        ("", [row("INFO", role_line())]),
        ("Python", _check_python()),
        ("One active checkout", _check_path_checkout(_claude_dir() / "CLAUDE.md")),
        ("GitHub CLI version", _check_gh_version()),
        ("GitHub CLI", _check_gh_auth()),
        ("Claude login", _check_claude_auth()),
        ("Sleep settings", _check_sleep()),
        ("Claude Code hooks", _check_claude_hooks(_claude_dir())),
        ("Managed hooks lock", _check_managed_hooks_only()),
        ("Chat summaries", _check_auto_compact(_claude_dir())),
        ("Scheduled jobs", _check_scheduled_jobs()),
        ("Checkouts and queues", _check_checkouts([OC_ROOT, *private.values()])),
        ("Placement (repoRoot)", _check_placement()),
        ("Worktree hooks", _check_worktree_hooks()),
        ("Release", _check_release_age()),
        ("Policy and context budget", _check_policy_and_budget()),
        ("Memory, standards and state", _check_memory(OC_ROOT) + _check_memory_link(OC_ROOT)),
        ("Install settings", [] if skip_settings else _check_install_settings()),
        ("Git identity", _check_git_identity()),
        ("Backlog error epics", _check_error_epic(repos)),
        ("Repo standards (docs/CONTRACT.md)", _check_standards(OC_ROOT, private)),
        ("State folder", _check_state_folder(hint=not daily_run) + _check_owner_files()),
        ("Temp folders", _check_temp_folder()),
        # Reads outside OC_ROOT warn and never fail when that context is absent, so a standalone clone stays healthy.
        ("Activation and skill links", _check_activation_links(_claude_dir(), OC_ROOT, _skills_root())),
        ("Voice copies", _check_voice_copies(OC_ROOT, _claude_dir() / "skills")),
        ("Schedules", _check_schedules()),
        ("Claude processes", _check_long_claude()),
        ("Computer memory", [] if daily_run else _check_pressure()),  # check_memory reads the same pressure in the daily run, once
        ("Remote reachability", _check_remotes_resolve(scanned)),
        ("Branch rules on GitHub", _check_branch_rules(scanned)),
    ]


def command_health() -> int:
    """Run every check on this machine's setup and print each decision it leaves; nothing when all is well. 1 when a check failed."""
    return print_report(health_results())
