"""Health checks of this install: skill and activation links, voice copies, the install's role, error epics, git identity, and the state and temp folders, run in order by cmd_health.py.
The other checks are in health_topology.py, health_standards.py, health_chat.py and health_machine.py."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from lib import failure_log, gh_budget, gitfiles, launchd, placement, process_table, run_scope, saved_state
from lib.limits import state_limits
from lib.local_config import OC_ROOT, is_maintainer, setting
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG
from lib.local_config import has_backlog_config, backlog_config

from lib.health_report import row
from lib.skill_links import link_states
from lib.skills_catalog import skill_dirs
from lib.repo_state import Problem


def _older_release(oc_root: Path, name: str, copy: bytes) -> bool:
    """The copy starts with the text an earlier commit of docs/<name> held, so it is out of date and nobody edited it."""
    commits = gitfiles.out(oc_root, "log", "--format=%H", "--", f"docs/{name}", timeout=30).split()
    shared = (gitfiles.run(oc_root, "show", f"{c}:docs/{name}", text=False, timeout=30).stdout for c in commits)
    return any(text and copy.startswith(text) for text in shared)


def _copy_differs(oc_root: Path, root: Path, name: str, source: Path) -> Problem:
    """Report a copy that lacks the current shared text: a warning for an older release, a failure for an edit."""
    old = _older_release(oc_root, name, (root / "docs" / name).read_bytes())
    what = "holds an older release of the shared text" if old else "changes the shared text"
    return row("WARN" if old else "FAIL", f"{root.name}/docs/{name} {what}. Copy it from {source} and keep its own sections after it.")


def _check_voice_copies(oc_root: Path, skills_dir: Path) -> list[Problem]:
    """A self-contained suite's docs/VOICE.md must start with this repo's shared text: any edit to the shared text fails, and a copy of an earlier release warns.
    A suite may add its own sections after it and is found from its skills linked into ~/.claude/skills, so no machine path is configured anywhere."""
    canonical = oc_root / "docs" / "VOICE.md"
    if not canonical.is_file():
        return [row("FAIL", "docs/VOICE.md is missing. CLAUDE.md imports it through ~/.claude/VOICE.md."
                            + ("" if is_maintainer() else " Run `olivercode update`, and report it if it stays."))]
    if not skills_dir.is_dir():
        return [row("INFO", "~/.claude/skills/ not present, so no copy was checked.")]
    roots = {link.resolve() for link in skills_dir.iterdir() if link.is_symlink() and link.exists()}
    roots = {skill.parent.parent for skill in roots if skill.parent.name == "skills"} - {oc_root.resolve()}
    suites = sorted(r for r in roots if (r / "docs" / "VOICE.md").is_file())
    if not suites:
        return [row("INFO", "no installed suite ships a docs/VOICE.md to check.")]
    found = []
    text = canonical.read_bytes()
    for root in suites:
        if (root / "docs" / "VOICE.md").read_bytes().startswith(text):
            found.append(row("OK", f"{root.name}/docs/VOICE.md keeps the shared text"))
        else:
            found.append(_copy_differs(oc_root, root, "VOICE.md", canonical))
    return found


def _check_activation_links(claude_dir: Path, oc_root: Path, skills_root: Path | None = None) -> list[Problem]:
    """Every link install makes in ~/.claude must resolve and point where it should: CLAUDE.md, VOICE.md, DESIGN.md, each agent and each skill link; a link to a moved or deleted checkout loads nothing and says nothing, so each failure prints the install command.
    A machine where install never ran, or a checkout it does not point at, is a warning."""
    fix = "Run `olivercode install` from the OliverCode checkout"
    links = [claude_dir / n for n in ("CLAUDE.md", "VOICE.md", "DESIGN.md", *launchd.AGENT_LINKS)]
    skills = claude_dir / "skills"
    links += sorted(p for p in skills.iterdir() if p.is_symlink()) if skills.is_dir() else []
    if not any(p.is_symlink() for p in links[:2]):
        return [row("WARN", "no activation links in ~/.claude, so install has not run here")]
    found = [row("FAIL", f"{a} is missing, so audit readers start with every tool. {fix} to restore it")
             for a in links[3:] if a.parent == claude_dir / "agents" and not a.exists() and not a.is_symlink()]
    found += [row("FAIL", f"{link} points at {os.readlink(link)}, which does not exist. {fix} to re-point it")
              for link in links if link.is_symlink() and not link.exists()]
    ours = {p.name: p for p in skill_dirs(oc_root / "skills")} if (oc_root / "skills").is_dir() else {}
    wanted = dict(ours)
    if skills_root is not None and skills_root.is_dir():
        for dirpath, dirnames, filenames in os.walk(skills_root):
            dirnames[:] = [d for d in dirnames if d != "docs" and not d.startswith(".")]
            if "SKILL.md" in filenames:
                if not Path(dirpath).resolve().is_relative_to(oc_root.resolve() / "skills"):
                    wanted[Path(dirpath).name] = Path(dirpath)
                dirnames[:] = []
    states = link_states(wanted, skills)
    if ours and not any(states[n] == "ok" for n in ours):
        found.append(row("WARN", "this checkout is not the machine's installed OliverCode "
                                 "(no ~/.claude/skills/ symlinks point here). To install, see docs/SETUP.md."))
        states = {n: st for n, st in states.items() if n not in ours}  # a fresh clone, fork or scratch copy is a valid state
    for name, state in states.items():
        if state in ("absent", "real"):
            found.append(row("FAIL", f"{name}: {'not linked into' if state == 'absent' else 'a folder, not a link, in'} ~/.claude/skills/. {fix}"))
        elif state == "elsewhere":
            found.append(row("FAIL", f"{name}: linked to {(skills / name).resolve()}; expected {wanted[name]}. {fix}"))
    return found or [row("OK", f"all {sum(map(Path.is_symlink, links))} activation links resolve")]


def role_line() -> str:
    """The line install and health print: a maintainer's settings name an engineBranch, and any other install is a user's (#1596)."""
    if branch := setting("engineBranch"):
        return f"This install is a maintainer: engineBranch is {branch}, so maintain tests OliverCode and a drain files its faults"
    return "This install is a user: no engineBranch is set, so maintain neither tests OliverCode nor files its faults"


def main_checkout_exists(root: Path) -> bool:
    """True when a checkout of the repo at `root` has main checked out, the users' view."""
    return f"branch refs/heads/{gitfiles.RELEASE_BRANCH}" in gitfiles.out(root, "worktree", "list", "--porcelain").splitlines()


def _check_maintainer(landing: list[Problem]) -> list[Problem]:
    """Each check a maintainer needs, OK or with its fix. `landing` is the canary's result, returned with them. A user's install has none."""
    if not is_maintainer():
        return landing
    here = gitfiles.out(OC_ROOT, "rev-parse", "--abbrev-ref", "HEAD").strip()
    fix = "run `olivercode install --maintainer`"
    rows = [
        (setting("engineBranch") == "staging", "engineBranch is staging", fix),
        (here == "staging", "this checkout is on staging", fix),
        (main_checkout_exists(OC_ROOT), "a main checkout holds the users' view", fix),
        (any(p.level == "OK" for p in landing), "the canary landing passes", "file the story the landing line names"),
    ]
    marks = [row("OK", what) if met else row("FAIL", f"{what} is not met: {how}") for met, what, how in rows[:3]]
    if not rows[3][0]:  # the canary already counts itself, and a failed landing keeps health clean
        marks.append(row("INFO", f"{rows[3][1]} is not met: {rows[3][2]}"))
    return landing + marks + [row("INFO", "this computer is a maintainer" if all(r[0] for r in rows) else "this computer is set up as a maintainer, but a check above fails")]


def _check_install_settings() -> list[Problem]:
    """One INFO line for a setting that holds a drain back: an install on a branch other than main with no engineBranch. It does not
    fail health, since a branch can be deliberate. A maintainer then gets the canary landing and the Maintainer section."""
    if not is_maintainer():
        here = gitfiles.out(OC_ROOT, "rev-parse", "--abbrev-ref", "HEAD").strip()
        if here and here not in (gitfiles.RELEASE_BRANCH, "HEAD"):
            return [row("INFO", f"this install is on {here} and engineBranch is not set, so a drain of the engine repo lands only from main; set engineBranch in olivercode.local.json to the branch the owner lands on")]
        return []
    return _check_maintainer(_canary_landing())


def _canary_landing() -> list[Problem]:
    """The quick gates and a short test sample, so a computer that cannot land says so in a minute. A failure is an INFO line naming
    the test, the likely cause and the story to file, and health stays clean."""
    validate = str(OC_ROOT / "scripts/validate.sh")
    gates = ("bloat", "quality", "refs", "docs")
    # shortcut: two modules that failed alone on one computer, swap in the next that does
    sample = ("test_placement", "test_repo_name_guard")
    runs = [(g, ["bash", validate, "--gate", g], OC_ROOT) for g in gates]
    runs.append(("tests", [sys.executable, "-m", "unittest", "-b", *sample], OC_ROOT / "tests"))
    for name, cmd, cwd in runs:
        try:
            done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            done = subprocess.CompletedProcess(cmd, 1, "", "")
        if done.returncode:
            failing = re.findall(r"^(?:FAIL|ERROR): (\S+ \(\S+\))", done.stdout + done.stderr, re.M)
            what = ", ".join(failing) or f"the {name} gate"
            return [row("SKIP", f"this computer cannot land: {what} fails here. The likely cause is a path, setting or tool that differs on this "
                                f"computer; file a story to fix {what}")]
    return [row("OK", f"this computer can land: the {', '.join(gates)} gates and {', '.join(sample)} pass")]


def _check_error_epic(repos: list[tuple[str, Path]]) -> list[Problem]:
    """A repo with a backlog config must have an errorEpic that is not deleted, so a failed-CI story can be filed. A failing result names
    the repo, the epic number and the config file to fix."""
    from lib.board_api import epic_of  # noqa: PLC0415

    if not repos:
        return [Problem("errorEpic", "no repos to check for error epics", level="INFO")]
    found = []
    for name, repo in repos:
        if not has_backlog_config(repo):
            continue
        epic = backlog_config(repo).get("errorEpic")
        src = repo / (BACKLOG_CONFIG if (repo / BACKLOG_CONFIG).is_file() else LOCAL_BACKLOG_CONFIG)
        here = {"repo": name, "path": str(repo), "fix": f"Set errorEpic to an open epic's issue number in {src}."}
        result = epic_of(repo, OC_ROOT, asked={}) if isinstance(epic, int) else None
        if not isinstance(epic, int):
            found.append(Problem("errorEpic", "is not set", **here))
        elif result is None:
            found.append(Problem("errorEpic", f"#{epic} could not be checked", **here))
        elif result[2] == "deleted":
            found.append(Problem("errorEpic", f"#{result[1]} is deleted", **here))
        elif result[2] not in ("open", "closed"):
            found.append(Problem("errorEpic", f"#{result[1]} could not be read", level="INFO", repo=name))
        else:
            found.append(Problem("errorEpic", f"#{result[1]} exists", level="OK", repo=name))
    return found


MIB = 1024 * 1024
GIB = 1024 * MIB
TEMP_LINE = "temp folder "  # each temp folder line starts with it, so maintain can tell its warnings from the others (#1638)


def folder_bytes(home: Path) -> int:
    """The bytes under a folder, with links left out so a link to a large file elsewhere is not counted here. `backups` is left out
    because those are kept on purpose and `maintain --fix` never clears them."""
    total = 0
    for dirpath, dirs, files in os.walk(home):
        if Path(dirpath) == home:
            dirs[:] = [d for d in dirs if d != "backups"]
        for name in files:
            full = os.path.join(dirpath, name)
            try:
                if not os.path.islink(full):
                    total += os.path.getsize(full)
            except OSError:  # a file replaced or removed after the listing is gone, so it is not counted
                continue
    return total


def _status_cpu_seconds() -> float:
    """The processor seconds one `olivercode where --json --fresh` answer takes, 0.0 when it cannot run."""
    import resource
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    try:
        subprocess.run([str(OC_ROOT / "scripts" / "olivercode"), "where", "--json", "--fresh"], capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        return 0.0
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    return after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime


def _check_state_folder(home: Path | None = None, limits: dict | None = None, hint: bool = True) -> list[Problem]:
    """The OliverCode home holds no more entries or bytes than docs/LIMITS.json allows (#997). Over a limit it fails and names the
    nightly job, `maintain --fix`, which clears the locks, dead output and oversized logs that grow the folder. The daily run is that job, so it passes `hint` False."""
    home = home or failure_log.home()
    limits = state_limits() if limits is None else limits
    entries = len(list(home.iterdir())) if home.is_dir() else 0
    size = folder_bytes(home)
    text = f"{home} holds {entries} entries and {size / MIB:.1f} MB outside backups"
    over = []
    if limits["stateEntries"] is not None and entries > limits["stateEntries"]:
        over.append(f"{entries} entries against a limit of {limits['stateEntries']}")
    if limits["stateBytes"] is not None and size > limits["stateBytes"]:
        over.append(f"{size / MIB:.1f} MB against a limit of {limits['stateBytes'] / MIB:.1f} MB")
    big = saved_state.over_cap(home, limits)
    if big:
        over.append(f"over its own cap: {', '.join(big)}")
    found = []
    if limits.get("statusSeconds") is not None and (cpu := _status_cpu_seconds()) > limits["statusSeconds"]:
        found.append(row("FAIL", f"one status answer took {cpu:.1f} s of processor time against a limit of {limits['statusSeconds']} s in docs/LIMITS.json"))
    if stuck := process_table.old_status_requests():
        found.append(row("FAIL", f"{len(stuck)} OliverCode status request(s) have run over {process_table.STATUS_SECONDS // 60} minutes"
                                 + (". Run `olivercode maintain --fix` to stop them" if hint else ".")))
    if over:
        return [row("FAIL", f"{text}, over the limit in docs/LIMITS.json: {'; '.join(over)}"
                            + (". Run `olivercode maintain --fix` to clear what is not live" if hint else ".")), *found]
    return [row("OK", f"{text}, within the limit in docs/LIMITS.json"), *found]


def _check_owner_files() -> list[Problem]:
    """The files the owner writes in the home: a repo-profiles.json or a skill the code cannot read is named, and nothing moves or repairs it."""
    bad = saved_state.unreadable()
    return [row("FAIL", f"{path} cannot be read. It is yours, so fix or remove it; nothing repairs it") for path in bad] or [row("OK", "the owner files in the home can be read")]


# shortcut: 3 s may miss a slow index, upgrade to an mdutil check if clean runs are wrong
SPOTLIGHT_WAIT = 3  # seconds a probe file has to appear in Spotlight


def _check_temp_folder(*bases: str) -> list[Problem]:
    """The entries and bytes of /tmp, which holds the run folders, and of the user temp folder, one line each with its most common name prefixes.
    Over run_scope's TEMP_ENTRIES or TEMP_BYTES a line warns. `bases` names other folders to read (#1617, #1638)."""
    folders = {os.path.realpath(f): f for f in bases or (run_scope.BASE, run_scope.user_temp())}.values()  # off macOS both can be one folder
    found = []
    for where in folders:
        entries, size, prefixes = run_scope.temp_folder(where)
        common = ", ".join(f"{name} ({n})" for name, n in prefixes) or "none"
        text = f"{TEMP_LINE}{where} holds {entries} entries and {size / GIB:.1f} GB; most common prefixes: {common}"
        if entries > run_scope.TEMP_ENTRIES or size > run_scope.TEMP_BYTES:
            found.append(row("WARN", f"{text}, past {run_scope.TEMP_ENTRIES} entries or {run_scope.TEMP_BYTES // GIB} GB. `olivercode maintain --fix` removes "
                                     "old run folders and old test leftovers, and the other entries are yours to clear"))
        else:
            found.append(row("OK", text))
    if not bases and sys.platform == "darwin" and (tree := placement.config().worktrees).is_dir():
        # Spotlight finding a probe file here means it indexes the run folders and adds load
        probe, end = tree / f"oc-spotlight-probe-{uuid.uuid4().hex}", time.time() + SPOTLIGHT_WAIT
        probe.touch()
        try:
            ask, hit = ["mdfind", "-onlyin", str(tree), "-name", probe.name], ""
            while True:
                try:  # a hung Spotlight reads as not found
                    hit = subprocess.run(ask, capture_output=True, text=True, timeout=SPOTLIGHT_WAIT + 1).stdout.strip()
                except subprocess.TimeoutExpired:
                    break
                if hit or time.time() >= end:
                    break
                time.sleep(1)
        finally:
            probe.unlink(missing_ok=True)
        if hit:
            found.append(row("WARN", f"Spotlight indexes {tree}. In System Settings, Spotlight, Search Privacy, add {tree.parent}"))
    return found


def _check_git_identity() -> list[Problem]:
    """The git user.name and user.email must be set, and the name should match GitHub; it only informs, and reads the OliverCode checkout's identity alone.
    shortcut: OliverCode identity only, upgrade to check managed repos if needed."""
    git_name = gitfiles.out(OC_ROOT, "config", "user.name").strip()
    git_email = gitfiles.out(OC_ROOT, "config", "user.email").strip()
    if not git_name or not git_email:
        return [row("INFO", "commits will fall back to the operating-system account name; set both git config user.name and user.email")]
    result = gh_budget.run(["api", "user", "--jq", ".login"], timeout=5)
    login = result.stdout.strip()
    if result.returncode == 0 and git_name.lower() != login.lower():
        return [row("INFO", f"git user.name is '{git_name}' but the signed-in GitHub account is '{login}'; set git config user.name to match")]
    return []
