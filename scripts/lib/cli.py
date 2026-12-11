"""Command-line plumbing shared by the launcher and the command modules: the command list, the usage text and argument helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

# The oldest Python the code runs on. The tests use unittest's enterContext (3.11), and the
# suite is run and passes on 3.12. Health, the launcher and the install fix text all read this one value.
MIN_PYTHON = (3, 12)
MIN_PYTHON_TEXT = ".".join(map(str, MIN_PYTHON))
# The oldest gh whose `api --paginate --slurp` the code calls (2.48).
MIN_GH = (2, 48)
MIN_GH_TEXT = ".".join(map(str, MIN_GH))
if sys.platform == "darwin":
    PYTHON_FIX = f"brew install python@{MIN_PYTHON_TEXT}, then put its bin folder first on PATH $(brew --prefix python@{MIN_PYTHON_TEXT})/libexec/bin"
    GH_FIX = "brew upgrade gh"
else:
    PYTHON_FIX = (f"sudo apt install python{MIN_PYTHON_TEXT} (Debian or Ubuntu) or sudo dnf install python{MIN_PYTHON_TEXT} (Fedora), "
                  f"then put python{MIN_PYTHON_TEXT} first on PATH")
    GH_FIX = "update gh from https://github.com/cli/cli/blob/trunk/docs/install_linux.md"


def gh_problem(run=subprocess.run) -> str | None:
    """Why the installed gh is too old, or None when it is new enough, absent or unreadable (a missing gh has its own message)."""
    try:
        found = re.search(r"gh version (\d+)\.(\d+)", run(["gh", "--version"], capture_output=True, text=True, timeout=10).stdout)
    except (OSError, subprocess.SubprocessError):
        return None
    if not found or (found := (int(found.group(1)), int(found.group(2)))) >= MIN_GH:
        return None
    return f"gh is {found[0]}.{found[1]} and OliverCode needs {MIN_GH_TEXT} or newer for `--paginate --slurp`: {GH_FIX}"


_SEARCH_DIRS = ("/opt/homebrew/bin", f"/opt/homebrew/opt/python@{MIN_PYTHON_TEXT}/libexec/bin", "/usr/local/bin")


def python_version(exe: str) -> tuple[int, int] | None:
    """The (major, minor) of an interpreter, or None when it does not run."""
    try:
        out = subprocess.run([exe, "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
                             capture_output=True, text=True, timeout=10).stdout.split()
        return int(out[0]), int(out[1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def newer_python() -> str | None:
    """A python3 at the minimum or newer, found on PATH and in the usual install folders, or None."""
    names = [f"python3.{m}" for m in range(20, MIN_PYTHON[1] - 1, -1)] + ["python3"]
    dirs = os.environ.get("PATH", "").split(os.pathsep) + list(_SEARCH_DIRS)
    for name in names:
        for d in dirs:
            exe = shutil.which(name, path=d) if d else None
            if exe and (python_version(exe) or (0, 0)) >= MIN_PYTHON:
                return exe
    return None


COMMANDS = [
    ("olivercode bootstrap DIR [--dry-run]", "Stamp the project template into a repo, per the bootstrap manifest"),
    ("olivercode backlog-setup [DIR] [--apply [--commit --story REF]]", "Set up or repair a repo's GitHub Project board, backlog config, owner-action, program, security and design labels and commit-msg hook. Dry run unless --apply, and --commit commits what it wrote under the story --story names"),
    ("olivercode discover --root DIR", "Scan for git repos and report what governance they already have"),
    ("olivercode install [--show-allow|--maintainer]",
     "Symlink CLAUDE.md, VOICE.md, DESIGN.md + skills into ~/.claude and add its hooks to "
     "settings.json (backs up anything it replaces). --show-allow prints the permission rules it "
     "adds and changes nothing. --maintainer makes this owner computer a maintainer"),
    ("olivercode uninstall", "Remove the links and settings.json hooks install wrote, restoring what it backed up"),
    ("olivercode place", "Check that every repo, worktree and backup on this machine lives under repoRoot (olivercode.local.json). Exits non-zero on any stray and names the fix"),
    ("olivercode commit-check FILE_OR_TEXT", "Run the commit-msg gate on a draft message in this repo and print every finding at once: each blocking one and each voice warning. It exits non-zero on a blocking finding, commits nothing, queues no card and logs no refusal. Run it before git commit"),
    ("olivercode worktree add N | fix [PATH]", "add creates story N's worktree from the default branch under _worktrees.noindex, sets core.hooksPath for that worktree, builds the hooks and links the virtualenv, so its first commit passes. fix does the same for a worktree made with git worktree add. A builder subagent needs no config step"),
    ("olivercode clean [--apply]", "Clear closed and merged work with --apply, else list it"),
    ("olivercode policy init [DIR]", "Write the default permission policy (.olivercode/policy.json) into a repo. The policy_guard hook then denies commands and paths outside it and asks first at a push or a mass delete, which the runner leaves for the owner"),
    ("olivercode validated record|check SHA", "Record a passing full validation of the working tree in ~/.olivercode/validated.jsonl, or check that a commit's tree has one under 7 days old. The pre-push hook refuses a push to main without it; OLIVERCODE_ALLOW_UNVALIDATED_PUSH=1 overrides"),
    ("olivercode gh-limit [clear|report|replay|--schedule|--unschedule|queue -- gh ...]", "Show whether the shared GitHub rate-limit hold is on and until when. clear lifts the hold early, report shows what each session spent, queue holds a gh command for the reset and replay or --schedule runs the queue"),
    ("olivercode board fit BODY_FILE --title TITLE --config FILE", "Reads a story body for its fit, with no model call: adds a Related line to a story body for each open story whose Files area overlaps and names each Files area path that is not on the branch stories land on (origin's copy, fetched first; the engineBranch on an OliverCode checkout) and that no Creates line names, and it changes no issue"),
    ("olivercode drain REPO [--parallel N] [--cap DOLLARS] [--foreground] | REPO... "
     "[--hours H] [--cap DOLLARS] [--goal TEXT] | --stop [--now]",
     "Start a detached process, with its log under the OliverCode home, that works a "
     "repo's open stories until none remain: REST-list them (epics, claimed and owner-"
     "gated skipped), P0 first, start builders one at a time while the computer has room, "
     "up to the machine-wide limit (`maxBuilders`, or up to N with `--parallel N`), and "
     "never two on the same files, drive each through run, validate and `olivercode land`,"
     " restart a builder once after a crash, a timeout or a refusal of its work, and "
     "comment the reason on a story that stops. Ends with one summary line and a run-end "
     "row in the run log. Closing the chat or terminal does not stop it; `--foreground` "
     "keeps it in the current terminal. Once the spend recorded since it started reaches "
     "100 US dollars at API prices, or what `--cap` names, it starts no new story or "
     "restart. With `--goal` or `--hours` it starts a heads down run: one detached process"
     " works the named repos, the first named first, until the hours pass (no end time "
     "unless `--hours` names one), no repo has work left or the spending cap is reached "
     "(no cap unless `--cap` names one), and `--goal` names what the run is for, and one "
     "reviewer judges it when the run ends. `--stop` tells the run to stop, so no new "
     "story starts and it ends after the work in progress, or at once with `--now`. "
     "While a run is in progress, "
     "only the run starts a drain for a repo it names"),
    ("olivercode watch [REPO] [--until-exit]", "Print one line per new stage row of the run log, such as `#169 in repo: validating`, and exit when a run ends or no drain holds the repo's run lock. With --until-exit, which needs REPO, print nothing while the drain runs and one line when it ends, with its landed and stopped counts and why. A session runs that form in the background. Reads only the run log, with no model or GitHub call"),
    ("olivercode owner add --session SID --step TEXT (--command CMD --error ERROR | --decision | --tab URL --after TEXT [--check TEXT]) | list | done ID|KIND [--answer TEXT] [--always ACTION] | summary", "Keep every step only the owner can take in ~/.olivercode/owner-queue.jsonl: add needs the session, the step and either the command tried with its error or --decision, and done keeps the words --answer gives, and --always ACTION makes that kind of line a standing rule in .olivercode/policy.json; neither changes a session's title or pin. A step prepared to its last screen takes --tab and --after, with --check to say how to verify it. summary prints what is open and what changed in seven days, with no model call"),
    ("olivercode speed REPO [--days N]",
     "Print the heads down report's speed and cost figures for REPO by day, or by 2-hour window"
     " with --days 1, with the stories closed on GitHub and what each chat session on this machine"
     " spent"),
    ("olivercode replay REPO --cap DOLLARS [--set FILE]",
     "Rebuild a fixed set of past stories with the builders as they are now, until the spend reaches DOLLARS,"
     " and compare pass count, lines, tests added and cost with the last run. Each is built from its starting"
     " commit in a throwaway copy that no git transfer leaves, so nothing lands, and passes when the fix's tests pass on it."
     " The built-in set is OliverCode's, and --set names a JSON list of [story, starting commit, fix commit]"),
    ("olivercode report [--days N]",
     "Print each saved day's report figures (stories, tokens, hours, validation, stops, cost)"
     " for the last N days (7 unset), catching up any day not yet saved"),
    ("olivercode docs-check", "Compare the launcher's command table, the gates table and the skills index against README.md and the docs, and fail on every miss with its fix"),
    ("olivercode health", "Run health checks on this machine: Claude Code hooks, skill links, voice copies, repo standards, remotes and file sizes"),
    ("olivercode update [--story REF]", "Pull this checkout's tracking branch fast-forward only, refusing a dirty, mid-rebase or diverged checkout with the one fix command, then re-run install and sync the private repos' hooks, committing them under the story with --story"),
    ("olivercode sync-hooks [REPO] [--commit [--story REF]]", "Converge hooks + core.hooksPath in the private and adopted repos, or in REPO alone, and with --commit commit the changed hook files"),
    ("olivercode maintain [--fix | --schedule | --unschedule]", "Check this machine and repair what is safe: dangling links, dead worktrees, iCloud-evicted git files. --schedule runs it daily"),
    ("olivercode status", "List each temporary change and the condition that undoes it. The daily "
     "maintain --fix runs the undo once the condition is met"),
    ("olivercode limits check [--root DIR]", "Print the tracked line count against the ceiling in docs/LIMITS.json. It warns when the count is over. It exits 0 whatever the count, and 1 on bad usage or outside a git repository"),
    ("olivercode wip save [--session ID] | list | restore REF [--to DIR]", "Snapshot uncommitted work (tracked and untracked) in this repo and its worktrees into refs/wip/ without touching the working tree, index or any branch. list shows the snapshots, restore checks one out into a new folder, and refs older than 7 days are pruned"),
    ("olivercode land WORKTREE STORY [--session SESSION_ID]",
     "Land a story's worktree on main: rebase on the default branch, validate (twice at most),"
     " push HEAD to the default branch (4 tries, then a paused retry for up to 10 minutes "
     "while main keeps moving), then fast-forward a clean main checkout and delete the story's"
     " worktree, local branch and remote branch. Work that does not land stays in its worktree"
     " with no pushed branch. The log is ~/.olivercode/land/land-REPO-N.log and ends RESULT "
     "pushed SHA, or a refusal word such as dirty-worktree or no-validate"),
    ("olivercode promote [--rollback]", "Move the owner's staging branch to main: with no drain running, no open P0 story, every changed file read by the audit, CI passed on staging's head and main an ancestor of staging, rehearse a main user's update, validate staging's head once, and tag main's old head archive/main-DATE and fast-forward main to it so every story keeps its commit, then label each story it carries on-main. A failed rehearsal or validation, or a validation over 300 seconds, a wait for a turn not counted, leaves main, staging and every label as they were. --rollback undoes the last release: it validates the previous release's content (the nearest archive/main-DATE tag) and pushes it to main as a new commit, so no history is rewritten"),
    ("olivercode guide [NAME | tour | skills | design]", "Print how work runs, the first steps, every command grouped by the job it does and every skill with the phrases that load it. With NAME, say what that command, gate, guard, scheduled job or skill does and where it lives. tour lists every feature and setting, skills the phrases that load each skill and design how to link your design file"),
]


def first_sentence(desc: str) -> str:
    """The description up to its first full stop. `olivercode guide NAME` prints the rest."""
    match = re.match(r"(.*?\.)(?=\s|$)", desc)
    return match.group(1) if match else desc


def print_usage() -> None:
    print("OliverCode Terminal Launcher\n")
    print("Commands:")
    for cmd, desc in COMMANDS:  # one short line each; `olivercode guide NAME` has the rest
        summary = first_sentence(desc)
        if len(summary) > 64:
            summary = summary[:63].rsplit(" ", 1)[0] + "…"
        if len(cmd) > 32:
            lines = textwrap.wrap(cmd, 98, initial_indent="  ", subsequent_indent="      ")
            print("\n".join(lines))
        print(f"  {'' if len(cmd) > 32 else cmd:<32} {summary}")
    print("\nNew here? Run: olivercode guide")


def take_root_flag(argv: list[str]) -> tuple[Path | None, list[str]]:
    """Pull `--root <dir>` out of argv. Returns (root or None, remaining args)."""
    if "--root" not in argv:
        return None, argv
    idx = argv.index("--root")
    if idx + 1 >= len(argv):
        print("Error: --root requires a directory.")
        sys.exit(1)
    root = Path(argv[idx + 1]).expanduser()
    if not root.is_dir():
        print(f"Error: --root {root} is not a directory.")
        sys.exit(1)
    return root, argv[:idx] + argv[idx + 2:]


def take_flag(argv: list[str], flag: str) -> tuple[bool, list[str]]:
    """Pull a bare flag such as `--dry-run` out of argv. Returns (whether it was there, the remaining args)."""
    return flag in argv, [a for a in argv if a != flag]


def take_value(argv: list[str], flag: str) -> tuple[str | None, list[str]]:
    """Pull `flag VALUE` out of argv. Returns (the value, or None when there is none, the remaining args); a caller tells a missing value from an absent flag by whether the flag is in argv."""
    if flag not in argv:
        return None, argv
    at = argv.index(flag)
    if at + 1 >= len(argv):
        return None, argv[:at]
    return argv[at + 1], argv[:at] + argv[at + 2:]


def require_dir(path: Path) -> bool:
    """True when `path` is a directory; otherwise prints the launcher's one error line and returns False."""
    if path.is_dir():
        return True
    print(f"Error: {path} is not a directory.")
    return False


def usage_line(cmd: str) -> str:
    """The usage line of the command's row in COMMANDS, or the bare name when the table has no row for it."""
    for row, _ in COMMANDS:
        if row.split()[1:2] == [cmd]:
            return row
    return f"olivercode {cmd}"


def reject_extra(cmd: str, rest: list[str]) -> None:
    """Unknown arguments must fail loudly.

    Rejecting them beats ignoring them: `sync-hooks --root /somewhere` would otherwise
    sync the default repos and print a success message for work done on the wrong ones. The error is one line with
    the command's usage and the guide command, so a typo costs a line, not the whole table.
    """
    if rest:
        print(f"Error: unexpected argument(s) for '{cmd}': {' '.join(rest)}. Usage: {usage_line(cmd)}. "
              f"Guide: olivercode guide {cmd}")
        sys.exit(1)


def flags(argv: list[str], valued: set[str]):
    """(values by flag, positionals), or None for an unknown or valueless flag."""
    vals: dict[str, str] = {}
    pos: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in valued:
            if i + 1 >= len(argv):
                return None
            vals[a] = argv[i + 1]
            i += 2
        elif a.startswith("--"):
            return None
        else:
            pos.append(a)
            i += 1
    return vals, pos
