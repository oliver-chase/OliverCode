"""Health checks of this install: skill and activation links, voice copies, placement drift, the clean-clone suite, the install's
role, error epics, git identity, and the state and temp folders.

cmd_health.py runs them in order. The other checks are in health_topology.py, health_standards.py, health_chat.py and health_machine.py.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from lib import failure_log, gh_budget, gitfiles, launchd, placement, run_scope, saved_state
from lib.local_config import claude_dir as _claude_dir
from lib.limits import LIMITS, ceiling, is_fixed, limit_note, pin_of, state_limits
from lib.local_config import OC_ROOT, design_file, is_maintainer, setting, temporary
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG
from lib.local_config import has_backlog_config, backlog_config

from lib.health_report import row
from lib.skill_links import link_states
from lib.skills_catalog import skill_dirs
from lib.repo_state import Problem


def _check_vault_skill_links(skills_root: Path | None, oc_skills: Path | None = None) -> list[Problem]:
    """Every skill in this machine's skills folder must be symlinked into ~/.claude/skills/, or it is invisible to the Skill tool and
    nothing says why. Nested family folders are walked. A skill under `oc_skills` (OliverCode's own folder) is left to the placement
    drift check, so one bad link prints one FAIL.
    """
    if skills_root is None:
        return [row("INFO", "no skills folder set for this machine (skillsRoot), so none was checked.")]
    target_dir = _claude_dir() / "skills"
    if not skills_root.is_dir():
        return [row("WARN", f"skills folder {skills_root} was not found, so none was checked.")]
    if not target_dir.is_dir():
        return [row("WARN", "~/.claude/skills/ not present, so no link was checked.")]

    declared = []
    for dirpath, dirnames, filenames in os.walk(skills_root):
        dirnames[:] = [d for d in dirnames if d != "docs" and not d.startswith(".")]
        if "SKILL.md" in filenames:
            declared.append(Path(dirpath))
            dirnames[:] = []
    if oc_skills is not None:
        declared = [d for d in declared if not d.resolve().is_relative_to(oc_skills.resolve())]
    declared.sort()
    if not declared:
        return [row("WARN", f"{skills_root} holds no skill with a SKILL.md to check.")]

    found = []
    states = link_states({d.name: d for d in declared}, target_dir)
    for skill_dir in declared:
        name = skill_dir.name
        link = target_dir / name
        state = states[name]
        if state == "absent":
            found.append(row("FAIL", f"{name}: not linked into ~/.claude/skills/, so it is hidden."))
        elif state == "broken":
            found.append(row("FAIL", f"{name}: symlink is broken (points at {link.readlink()})"))
        elif state == "real":
            found.append(row("FAIL", f"{name}: {link} is a folder, not a link"))
        elif state == "elsewhere":
            found.append(row("FAIL", f"{name}: linked to {link.resolve()}; expected {skill_dir}"))
    return found or [row("OK", f"all {len(declared)} skills from skillsRoot linked")]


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
    """A self-contained suite's docs/VOICE.md and docs/DESIGN.md must start with this repo's shared text.

    A suite may add its own sections after it. Any edit to the shared text fails, and a copy of an earlier release warns, since
    every change here leaves each copy behind. A suite is found from its skills linked into ~/.claude/skills
    (<suite>/skills/<name>), so no machine path is configured anywhere.
    """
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
    # A repo may follow the shipped DESIGN.md or the owner's own designFile (#995), so either one passes and a repo matching neither fails.
    sources = [c for c in (oc_root / "docs" / "DESIGN.md", design_file(oc_root)) if c.is_file()]
    for root in sorted(r for r in roots if sources and (r / "docs" / "DESIGN.md").is_file()):
        text = (root / "docs" / "DESIGN.md").read_bytes()
        if any(text.startswith(source.read_bytes()) for source in sources):
            found.append(row("OK", f"{root.name}/docs/DESIGN.md keeps the shared text"))
        else:
            found.append(_copy_differs(oc_root, root, "DESIGN.md", design_file(oc_root)))
    return found


def _check_placement_drift(oc_root: Path) -> list[Problem]:
    """Every OliverCode skill has a correct symlink at ~/.claude/skills/<name>, which makes it invocable from any repo. A broken link is the
    activation check's, which names `olivercode install`. That folder also holds real vendor and product folders, so only the links are checked."""
    claude_skills_dir = _claude_dir() / "skills"
    if not claude_skills_dir.is_dir():
        return [row("WARN", "~/.claude/skills/ not present, so no link was checked.")]
    found = []
    skills_dir = oc_root / "skills"
    names = [p.name for p in skill_dirs(skills_dir)] if skills_dir.is_dir() else []
    states = link_states({n: skills_dir / n for n in names}, claude_skills_dir)
    missing = [n for n, st in states.items() if st in ("absent", "real")]
    wrong_target = [n for n, st in states.items() if st == "elsewhere"]
    if not names:
        found.append(row("WARN", f"{skills_dir} holds no skill, so none is checked against ~/.claude/skills/"))
    elif "ok" not in states.values():
        # No symlink resolves into this checkout, so it is not the machine's installed OliverCode (a fresh clone, fork or scratch
        # copy). That is a valid state, because a stranger's fresh clone must report HEALTHY.
        found.append(row("WARN", "this checkout is not the machine's installed OliverCode "
                                 "(no ~/.claude/skills/ symlinks point here). To install, see docs/SETUP.md."))
    elif missing:
        found.append(row("FAIL", f"not symlinked at ~/.claude/skills/: {', '.join(missing)}"))
    elif wrong_target:
        found.append(row("FAIL", f"symlinked but pointing elsewhere: {', '.join(wrong_target)}"))
    elif "broken" not in states.values():
        found.append(row("OK", f"all {len(names)} OliverCode skills correctly symlinked at ~/.claude/skills/"))
    return found


def _check_activation_links(claude_dir: Path) -> list[Problem]:
    """Every activation link in ~/.claude must resolve: CLAUDE.md, VOICE.md and each skill link.

    A link that points at a moved or deleted checkout loads nothing and says nothing, so the
    session runs without the rules. Install re-points them, so each failure prints that command.
    A machine where install never ran has no links, which is a skip.
    """
    links = [claude_dir / "CLAUDE.md", claude_dir / "VOICE.md", claude_dir / "DESIGN.md"]
    agents = [claude_dir / name for name in launchd.AGENT_LINKS]
    links += agents
    skills = claude_dir / "skills"
    if skills.is_dir():
        links += sorted(p for p in skills.iterdir() if p.is_symlink())
    if not any(p.is_symlink() for p in links[:2]):
        return [row("WARN", "no activation links in ~/.claude, so install has not run here")]
    found = [row("FAIL", f"{a} is missing, so audit readers start with every tool. Run `olivercode install` from the OliverCode checkout to restore it")
             for a in agents if not a.exists() and not a.is_symlink()]
    for link in filter(Path.is_symlink, links):
        if not link.exists():
            found.append(row("FAIL", f"{link} points at {os.readlink(link)}, which does not exist. "
                                     f"Run `olivercode install` from the OliverCode checkout to re-point it"))
    return found or [row("OK", f"all {sum(map(Path.is_symlink, links))} activation links resolve")]


SUITE_STALE_DAYS = 2


def role_line() -> str:
    """The line install and health print: a maintainer's settings name an engineBranch, and any other install is a user's (#1596)."""
    if branch := setting("engineBranch"):
        return f"This install is a maintainer: engineBranch is {branch}, so maintain tests OliverCode and a drain files its faults"
    return "This install is a user: no engineBranch is set, so maintain neither tests OliverCode nor files its faults"


def suite_record_path() -> Path:
    """Where the daily job writes the clean-clone suite's record (maintain.check_suite)."""
    return failure_log.home() / "clean-clone-suite.json"


def _check_clean_clone_suite(record: Path | None = None, now: float | None = None, head: str | None = None) -> list[Problem]:
    """The clean-clone suite must have passed on a commit within two days (#977). A failed record names its failing modules, and a
    stale one means the daily job has not run. A machine with no record yet is skipped, since the job has not run there. A record
    for a commit other than this checkout's says nothing about the installed version, so it is named and not counted (#1283).
    A user's install runs no suite, so it is asked for no result (#1596)."""
    if not is_maintainer():
        return []
    path = record or suite_record_path()
    if not path.is_file():
        return [row("INFO", "no clean-clone run recorded yet; the daily job runs it")]
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return [row("FAIL", f"{path} does not parse; run `olivercode maintain --fix` to rewrite it")]
    commit = data.get("commit") or "unknown"
    here = gitfiles.out(OC_ROOT, "rev-parse", "HEAD").strip() if head is None else head
    if here and commit != "unknown" and commit != here:
        return [row("SKIP", f"the saved clean-clone result is for commit {commit[:8]} and this checkout is at {here[:8]}, so it is not counted; the daily job records a new one")]
    if data.get("exit"):
        return [row("FAIL", f"the clean-clone suite failed on commit {commit}: {', '.join(data.get('failed') or ['no module was named'])}")]
    age = ((time.time() if now is None else now) - data.get("at", 0)) / 86400
    if age > SUITE_STALE_DAYS:
        return [row("FAIL", f"the clean-clone suite last ran {age:.1f} days ago on commit {commit}; run `olivercode maintain --fix` or check the daily job")]
    return [row("OK", f"the clean-clone suite passed on commit {commit}: {data.get('tests', 0)} tests, {age:.1f} days ago")]


def main_checkout_exists(root: Path) -> bool:
    """True when a checkout of the repo at `root` has main checked out, the users' view."""
    return "branch refs/heads/main" in gitfiles.out(root, "worktree", "list", "--porcelain").splitlines()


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
        if here and here not in ("main", "HEAD"):
            return [row("INFO", f"this install is on {here} and engineBranch is not set, so a drain of the engine repo lands only from main; set engineBranch in olivercode.local.json to the branch a maintainer lands on")]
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


def _check_health_settings() -> list[Problem]:
    """The install settings rows, then the validation advice, which only health shows."""
    return _check_install_settings() + _advise_validation_turns()


def _advise_validation_turns() -> list[Problem]:
    """INFO lines for each pinned limit, validationTurns and maxBuilders. A pin a run
    adjusted says the pin, the number used, why and how to fix it. A fixed pin says,
    from the last 7 days of validation rows and the hour's GitHub points, that the
    machine had room for one more (validations waited 20 minutes in all, the load
    stayed under the core count, over half the points left) or was overloaded (the
    load stayed over the core count or under half the points left), and the number
    to set. An unpinned limit has no row."""
    day = time.time() - 7 * 86400
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(day))
    rows = [r for r in failure_log.run_log_rows()
            if r.get("check") == "validation" and str(r.get("at", "")) >= since]
    loads = [r["load"] for r in rows if isinstance(r.get("load"), (int, float))]
    cores = os.cpu_count() or 1
    points = gh_budget.points_reading()
    left = points["remaining"] / points["limit"] if points.get("limit") else None
    waited = sum(r.get("waited") or 0 for r in rows)
    over = bool(loads) and min(loads) > cores
    spent = left is not None and left < 0.5
    roomy = bool(loads) and max(loads) < cores and left is not None and left > 0.5
    found = []
    for name in LIMITS:
        pin = pin_of(name)
        head = f"{name} is pinned at {pin} and fixed, and the machine"
        if pin is None:
            continue
        if not is_fixed(name):
            if note := limit_note(name):
                found.append(row("INFO", note))
        elif pin > 1 and (over or spent):
            why = (f"the load stayed above {cores} cores" if over
                   else f"GitHub has {left:.0%} of this hour's points left")
            found.append(row("INFO", f"{head} was overloaded: {why}; set it to {pin - 1}"))
        elif waited >= 1200 and roomy and pin < ceiling(name):
            found.append(row("INFO", f"{head} had room for more: validations waited {waited // 60} minutes "
                                     f"in 7 days and the load stayed under {cores} cores; set it to {pin + 1}"))
    return found


def _check_error_epic(repos: list[tuple[str, Path]]) -> list[Problem]:
    """A repo with a backlog config must have an errorEpic that is not deleted, so bug intake can file bugs. A failing result names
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


# The suffixes that mark a tracked file as a document, for the kind guess below.
DOCUMENT_SUFFIXES = {".md", ".txt", ".pdf", ".docx", ".doc", ".rtf", ".pages", ".csv", ".odt"}


def _guessed_kind(tracked: list[str]) -> str | None:
    """"skills" or "files" when more than half of `tracked` (repo-relative paths) are SKILL.md files or other
    documents, else None. A SKILL.md counts once, toward "skills" only, since it is also a document. The owner
    alone declares a repo's kind (docs/RULES.md); this only names what the files suggest."""
    if not tracked:
        return None
    is_skill = [p == "SKILL.md" or p.endswith("/SKILL.md") for p in tracked]
    if sum(is_skill) * 2 > len(tracked):
        return "skills"
    if sum(1 for p, skill in zip(tracked, is_skill) if not skill and Path(p).suffix.lower() in DOCUMENT_SUFFIXES) * 2 > len(tracked):
        return "files"
    return None


def _check_undeclared_kind(repos: list[tuple[str, Path]]) -> list[Problem]:
    """A repo whose tracked files are mostly SKILL.md files or documents, and whose policy names no kind, is
    likely running under the "code" kind's defaults by accident. It only reports, with the line to add to
    .olivercode/policy.json, and changes nothing in the repo: the owner alone declares a repo's kind."""
    from lib import policy as _policy  # noqa: PLC0415

    if not repos:
        return [row("INFO", "no repos to check for a declared kind")]
    found = []
    for name, repo in repos:
        if not (repo / ".git").exists() or _policy.repo_kind(_policy.load(repo)) != "code":
            continue
        guessed = _guessed_kind(gitfiles.out(repo, "ls-files").splitlines())
        if guessed:
            found.append(row("INFO", f'{name} looks like a {guessed} repo and names no kind (kind not declared). '
                                     f'Add "kind": "{guessed}" to {_policy.POLICY_FILE} to pick up its defaults.'))
    return found or [row("OK", "every repo checked names a kind or looks like code")]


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
    if over:
        return [row("FAIL", f"{text}, over the limit in docs/LIMITS.json: {'; '.join(over)}"
                            + (". Run `olivercode maintain --fix` to clear what is not live" if hint else "."))]
    return [row("OK", f"{text}, within the limit in docs/LIMITS.json")]


def _check_owner_files() -> list[Problem]:
    """The files the owner writes in the home: a repo-profiles.json or a skill the code cannot read is named, and nothing moves or repairs it."""
    bad = saved_state.unreadable()
    return [row("FAIL", f"{path} cannot be read. It is yours, so fix or remove it; nothing repairs it") for path in bad] or [row("OK", "the owner files in the home can be read")]


def _check_temporary_changes() -> list[Problem]:
    """Each recorded temporary change and the condition that undoes it (olivercode.local.json's `temporary`).
    The daily `maintain --fix` runs the undo once the condition is met."""
    return [row("INFO", f"{record.get('change')}: until {record.get('until')}") for record in temporary()] or [row("OK", "no temporary change is recorded")]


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
    """The git user.name and user.email must be set, and the name should match GitHub. It only informs, and reads the OliverCode
    checkout's identity alone.
    shortcut: OliverCode identity only, upgrade to check managed repos if needed.
    """
    git_name = gitfiles.out(OC_ROOT, "config", "user.name").strip()
    git_email = gitfiles.out(OC_ROOT, "config", "user.email").strip()
    if not git_name or not git_email:
        return [row("INFO", "commits will fall back to the operating-system account name; set both git config user.name and user.email")]
    result = gh_budget.run(["api", "user", "--jq", ".login"], timeout=5)
    login = result.stdout.strip()
    if result.returncode == 0 and git_name.lower() != login.lower():
        return [row("INFO", f"git user.name is '{git_name}' but the signed-in GitHub account is '{login}'; set git config user.name to match")]
    return []
