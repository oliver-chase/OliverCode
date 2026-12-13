"""Pattern checks the quality gate runs over the source."""

from __future__ import annotations

import re
from fnmatch import fnmatch
from pathlib import Path

# a git read of main; the branch comes from agent_loop.default_branch, never a literal
GIT_READ_OF_MAIN = re.compile(
    r"(gitfiles\.run|subprocess\.run|_git)\(.*(origin/main|\"main\"|'main')")


# shortcut: one-line gitfiles.run, subprocess.run and _git calls only, so a split call passes,
# upgrade when one does
CHECKS_ON_THE_INSTALL = (
    "scripts/lib/maintain.py", "scripts/lib/main_checkout.py", "scripts/lib/health_standards.py")


def hardcoded_main(dir_: str, files: list[str]) -> list[str]:
    """Each line of the install's checks that reads git for main, not from default_branch."""
    found = []
    for rel in files:
        if rel not in CHECKS_ON_THE_INSTALL:
            continue
        text = (Path(dir_) / rel).read_text(encoding="utf-8", errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            if GIT_READ_OF_MAIN.search(line) and "default_branch" not in line:
                found.append(f"{rel}:{n}")
    return found


# A call that deletes a worktree, a local branch or an origin branch. placement.py holds the rule they all go through.
REMOVAL_CALL = re.compile(r'"worktree",\s*"remove"|"branch",\s*"-[dD]"|"push".*"--delete"')
# The calls each file still makes outside placement.py; each stage that moves a caller lowers its row, and temp_worktree stays.
REMOVAL_BASELINE = {"scripts/lib/gitfiles.py": 1}


# shortcut: a removal call on one line and no `shutil.rmtree`, which cannot be told from a scratch folder, upgrade when a delete slips past
def removals(dir_: str, files: list[str]) -> list[str]:
    """Each removal call in scripts/lib outside placement.py and this file beyond REMOVAL_BASELINE, and each file whose baseline lists more calls than it has."""
    if "scripts/lib/placement.py" not in files:
        return []
    found = []
    for rel in files:
        if not (rel.startswith("scripts/lib/") and rel.endswith(".py")) or rel in ("scripts/lib/placement.py", "scripts/lib/quality_checks.py"):  # the rule, and the pattern that names it
            continue
        lines = (Path(dir_) / rel).read_text(encoding="utf-8", errors="replace").splitlines()
        hits = [n for n, line in enumerate(lines, 1) if REMOVAL_CALL.search(line)]
        allowed = REMOVAL_BASELINE.get(rel, 0)
        if len(hits) > allowed:
            found += [f"{rel}:{n} removes without placement.remove_checkout or remove_branch" for n in hits[allowed:]]
        elif len(hits) < allowed:
            found.append(f"{rel} has {len(hits)} removal call(s) and its baseline lists {allowed}; lower REMOVAL_BASELINE")
    return found


# A path under the OliverCode home written in code: `home() / "NAME"`, `home_path() / "NAME"` or `".olivercode" / "NAME"`.
HOME_PATH = re.compile(r"""(?<!Path\.)(?:\bhome\(\)|\bhome_path\(\)|"\.olivercode")\s*/\s*['"]([\w.\-]+)['"]""")
# The first names under the home that code uses and saved_state.FILES does not list yet; a row in FILES removes the entry.
HOME_BASELINE = {"chat-tokens", "unscheduled"}


# shortcut: a literal name beside a `home()` call only, so a name held in a constant or a variable passes, upgrade when one slips past
def home_files(dir_: str, files: list[str]) -> list[str]:
    """Each home path in scripts/ code whose first name no saved_state.FILES row covers and HOME_BASELINE does not list, and each baseline name now listed or unused."""
    if "scripts/lib/saved_state.py" not in files:
        return []
    from lib import saved_state
    listed = {key.split("/")[0] for key in saved_state.FILES}
    found, used = [], set()
    for rel in files:
        if not rel.startswith("scripts/") or not rel.endswith(".py") or rel == "scripts/lib/quality_checks.py":
            continue
        for n, line in enumerate((Path(dir_) / rel).read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            for name in HOME_PATH.findall(line):
                used.add(name)
                if name not in HOME_BASELINE and not any(fnmatch(name, key) for key in listed):
                    found.append(f"{rel}:{n} writes {name} under the home, which saved_state.FILES does not list")
    found += [f"HOME_BASELINE lists {name}, which is now listed or unused; remove it" for name in sorted(HOME_BASELINE)
              if name not in used or any(fnmatch(name, key) for key in listed)]
    return found


# A `.py` list that starts with "gh" is a call to gh, unless it is handed to the queue or the write count. A `.sh` line that runs gh.
GH_LIST = re.compile(r'\[\s*"gh"\s*(?:,|\]\s*\+)')
GH_NOT_A_CALL = ("enqueue(", "sends_a_write(", "record_if_write(")
GH_SHELL = re.compile(r"(?:^|[\s($`|&;])gh\s+(?:api|pr|issue|auth|repo|project|run|release|search|--version)\b")
# The files that still call gh themselves; each stage that moves a caller to gh_budget.run removes its files.
DIRECT_GH_BASELINE = {
    "scripts/hooks/status_hint.py", "scripts/lib/board_api.py", "scripts/lib/cli.py", "scripts/lib/health_checks.py",
    "scripts/lib/health_topology.py", "scripts/lib/placement.py", "scripts/lib/repo_state.py", "scripts/lib/report_days.py",
    "skills/audit/scripts/done_check.py", "skills/audit/scripts/findings.py", "skills/backlog/scripts/batch_project.py",
    "skills/backlog/scripts/check_board_hygiene.py", "skills/backlog/scripts/check_kanban_baseline.py",
    "core/hooks/gates/commit-msg.sh", "core/hooks/gates/owner-identifiers.sh"}
# It runs gh as a new user in a new HOME to test the real tool, so it stays.
DIRECT_GH_EXEMPT = {"scripts/first_run_check.sh"}


def _runs_gh(rel: str, text: str) -> bool:
    if rel.endswith(".py"):
        return any(not any(w in line[:m.start()] for w in GH_NOT_A_CALL)
                   for line in text.splitlines() for m in GH_LIST.finditer(line))
    if "gh-limit run" in text:
        return False
    return any(GH_SHELL.search(line) for line in text.splitlines() if not line.lstrip().startswith(("#", "echo")))


# shortcut: a `.py` list that starts with "gh" on one line and a `.sh` line that starts with `gh`, so a command built in a variable passes, upgrade when one does
def direct_gh_calls(dir_: str, files: list[str]) -> list[str]:
    """Each file outside gh_budget.py that runs gh itself and DIRECT_GH_BASELINE does not list, and each baseline file that no longer does."""
    if "scripts/lib/gh_budget.py" not in files:
        return []
    direct = set()
    for rel in files:
        name = rel.rsplit("/", 1)[-1]
        if not rel.endswith((".py", ".sh")) or rel in DIRECT_GH_EXEMPT or rel.startswith("tests/") or name.startswith("test_") or name == "gh_budget.py":
            continue
        if _runs_gh(rel, (Path(dir_) / rel).read_text(encoding="utf-8", errors="replace")):
            direct.add(rel)
    found = [f"{rel} runs gh itself; call gh_budget.run, or `olivercode gh-limit run -- gh ...` from a shell file" for rel in sorted(direct - DIRECT_GH_BASELINE)]
    return found + [f"DIRECT_GH_BASELINE lists {rel}, which no longer runs gh itself; remove it" for rel in sorted(DIRECT_GH_BASELINE - direct)]
