"""Health checks, run in order by cmd_health.py: skill and activation links, voice copies, placement, the clean-clone suite and the
state and temp folders.

`health_topology.py`, `health_standards.py`, `health_chat.py` and `health_machine.py` hold the other checks.
Every check returns (passed, failed, skipped), and one that prints [WARN] adds warned as a fourth value, for the launcher's tally.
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

from lib import failure_log, gitfiles, placement, run_scope
from lib.local_config import claude_dir as _claude_dir
from lib.limits import read_limits
from lib.local_config import OC_ROOT, design_file, setting
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG
from lib.local_config import has_backlog_config, backlog_config

from lib.health_topology import _check_maintainer
from lib.skill_links import broken_links, link_states
from lib.skills_catalog import skill_dirs


def _check_vault_skill_links(skills_root: Path | None, oc_skills: Path | None = None) -> tuple[int, ...]:
    """Every skill in this machine's skills folder must be symlinked into ~/.claude/skills/.

    A skill under `oc_skills` (OliverCode's own folder) is left to the placement drift check,
    so one bad link prints one FAIL.

    A skill with no matching symlink is invisible to the Skill tool and nothing says
    why. Walks nested skill folders, so a skill under any family subfolder is
    still found. The folder comes from local_config; a machine
    with none set has nothing to check here.
    """
    print("\nSkill links:")
    if skills_root is None:
        print("  [INFO] no skills folder set for this machine (skillsRoot) — not checked")
        return 0, 0, 0
    target_dir = _claude_dir() / "skills"

    if not skills_root.is_dir():
        print(f"  [WARN] skills folder {skills_root} not found — skipping")
        return 0, 0, 0, 1
    if not target_dir.is_dir():
        print("  [WARN] ~/.claude/skills/ not present — skipping")
        return 0, 0, 0, 1

    non_skill_dirs = {"docs"}
    declared = []
    for dirpath, dirnames, filenames in os.walk(skills_root):
        dirnames[:] = [d for d in dirnames if d not in non_skill_dirs and not d.startswith(".")]
        if "SKILL.md" in filenames:
            declared.append(Path(dirpath))
            dirnames[:] = []
    if oc_skills is not None:
        declared = [d for d in declared if not d.resolve().is_relative_to(oc_skills.resolve())]
    declared.sort()

    if not declared:
        print(f"  [WARN] {skills_root} holds no skill with a SKILL.md — skipping")
        return 0, 0, 0, 1

    passed = failed = 0
    states = link_states({d.name: d for d in declared}, target_dir)
    for skill_dir in declared:
        name = skill_dir.name
        link = target_dir / name
        state = states[name]
        if state == "absent":
            print(f"  [FAIL] {name}: not linked into ~/.claude/skills/ — invisible to the Skill tool")
            failed += 1
        elif state == "broken":
            print(f"  [FAIL] {name}: symlink is broken (points at {link.readlink()})")
            failed += 1
        elif state == "real":
            print(f"  [FAIL] {name}: {link} is a folder, not a link")
            failed += 1
        elif state == "elsewhere":
            print(f"  [FAIL] {name}: linked to {link.resolve()}; expected {skill_dir}")
            failed += 1
        else:
            passed += 1
    if passed and not failed:
        print(f"  [OK] all {passed} skills from skillsRoot linked")
    return passed, failed, 0


def _older_release(oc_root: Path, name: str, copy: bytes) -> bool:
    """The copy starts with the text an earlier commit of docs/<name> held, so it is out of date and nobody edited it."""
    commits = gitfiles.out(oc_root, "log", "--format=%H", "--", f"docs/{name}", timeout=30).split()
    shared = (gitfiles.run(oc_root, "show", f"{c}:docs/{name}", text=False, timeout=30).stdout for c in commits)
    return any(text and copy.startswith(text) for text in shared)


def _copy_differs(oc_root: Path, root: Path, name: str, source: Path) -> tuple[int, int]:
    """Report a copy that lacks the current shared text, as (failed, warned): a warning for an older release, a failure for an edit."""
    old = _older_release(oc_root, name, (root / "docs" / name).read_bytes())
    what = "holds an older release of the shared text" if old else "changes the shared text"
    print(f"  [{'WARN' if old else 'FAIL'}] {root.name}/docs/{name} {what} — copy it from {source} and keep its own sections after it")
    return int(not old), int(old)


def _check_voice_copies(oc_root: Path, skills_dir: Path) -> tuple[int, ...]:
    """A self-contained suite's docs/VOICE.md must start with this repo's docs/VOICE.md.

    A suite may add its own sections after the shared text. Any edit to the shared text
    fails, and a copy of an earlier release warns, since every change here leaves each copy behind.

    A suite ships its own copy so it runs without OliverCode, and nothing else notices
    when one copy is edited and the others are not. A suite is found from its skills
    linked into ~/.claude/skills (<suite>/skills/<name>), so no machine path is
    configured anywhere.
    """
    print("\nVoice copies:")
    canonical = oc_root / "docs" / "VOICE.md"
    if not canonical.is_file():
        print("  [FAIL] docs/VOICE.md missing — CLAUDE.md imports it through ~/.claude/VOICE.md")
        return 0, 1, 0
    if not skills_dir.is_dir():
        print("  [INFO] ~/.claude/skills/ not present — not checked")
        return 0, 0, 0
    suites = set()
    all_roots = set()
    for link in skills_dir.iterdir():
        if not (link.is_symlink() and link.exists()):
            continue
        skill = link.resolve()
        root = skill.parent.parent
        if skill.parent.name == "skills" and root != oc_root.resolve():
            all_roots.add(root)
            if (root / "docs" / "VOICE.md").is_file():
                suites.add(root)
    if not suites:
        print("  [INFO] no installed suite ships docs/VOICE.md — not checked")
        return 0, 0, 0
    passed = failed = warned = 0
    text = canonical.read_bytes()
    for root in sorted(suites):
        if (root / "docs" / "VOICE.md").read_bytes().startswith(text):
            print(f"  [OK] {root.name}/docs/VOICE.md keeps the shared text")
            passed += 1
        else:
            bad, old = _copy_differs(oc_root, root, "VOICE.md", canonical)
            failed, warned = failed + bad, warned + old
    # A repo may follow the shipped DESIGN.md or the owner's own designFile (#995), so either one passes and a repo matching neither fails.
    sources = [c for c in (oc_root / "docs" / "DESIGN.md", design_file(oc_root)) if c.is_file()]
    if sources:
        for root in sorted(r for r in all_roots if (r / "docs" / "DESIGN.md").is_file()):
            text = (root / "docs" / "DESIGN.md").read_bytes()
            if any(text.startswith(source.read_bytes()) for source in sources):
                print(f"  [OK] {root.name}/docs/DESIGN.md keeps the shared text")
                passed += 1
            else:
                bad, old = _copy_differs(oc_root, root, "DESIGN.md", design_file(oc_root))
                failed, warned = failed + bad, warned + old
    return passed, failed, 0, warned


def _check_placement_drift(oc_root: Path) -> tuple[int, ...]:
    print("\nPlacement drift (docs/RULES.md):")
    passed = 0
    failed = 0
    warned = 0

    # (a)/(b) Every OliverCode skill must have a live, correctly-targeted symlink at
    # ~/.claude/skills/<name> -- that's the mechanism making it invocable from any repo.
    # ~/.claude/skills/ is a real directory (not one whole-directory symlink) holding a
    # mix of individual symlinks (orchestration + personal) and real, untracked product/
    # GTM and vendor content -- only the symlinked half is checkable from here.
    claude_skills_dir = _claude_dir() / "skills"
    if not claude_skills_dir.is_dir():
        print("  [WARN] ~/.claude/skills/ not present — skipping")
        warned += 1
    else:
        skills_dir = oc_root / "skills"
        oc_skill_names = [p.name for p in skill_dirs(skills_dir)] if skills_dir.is_dir() else []
        states = link_states({n: skills_dir / n for n in oc_skill_names}, claude_skills_dir)
        installed = [n for n, st in states.items() if st == "ok"]
        missing = [n for n, st in states.items() if st in ("absent", "real")]
        wrong_target = [n for n, st in states.items() if st == "elsewhere"]
        if not oc_skill_names:
            print(f"  [WARN] {skills_dir} holds no skill, so none is checked against ~/.claude/skills/")
            warned += 1
        elif not installed:
            # Zero symlinks resolve into THIS checkout: it isn't the machine's installed
            # OliverCode (fresh clone, fork, or scratch copy). That's a valid state, not
            # drift, because a stranger's fresh clone must report HEALTHY.
            print(f"  [WARN] this checkout is not the machine's installed OliverCode "
                  f"(no ~/.claude/skills/ symlinks point here) — to install, see docs/SETUP.md")
            warned += 1
        elif missing:
            print(f"  [FAIL] not symlinked at ~/.claude/skills/: {', '.join(missing)}")
            failed += 1
        elif wrong_target:
            print(f"  [FAIL] symlinked but pointing elsewhere: {', '.join(wrong_target)}")
            failed += 1
        elif "broken" not in states.values():
            print(f"  [OK] all {len(oc_skill_names)} OliverCode skills correctly symlinked at ~/.claude/skills/")
            passed += 1

        broken = broken_links(claude_skills_dir)
        if broken:
            print(f"  [FAIL] broken symlinks in ~/.claude/skills/: {', '.join(broken)}")
            failed += 1
        else:
            passed += 1

    return passed, failed, 0, warned


def _check_activation_links(claude_dir: Path) -> tuple[int, ...]:
    """Every activation link in ~/.claude must resolve: CLAUDE.md, VOICE.md and each skill link.

    A link that points at a moved or deleted checkout loads nothing and says nothing, so the
    session runs without the rules. Install re-points them, so each failure prints that command.
    A machine where install never ran has no links, which is a skip.
    """
    passed = failed = 0
    links = [claude_dir / "CLAUDE.md", claude_dir / "VOICE.md", claude_dir / "DESIGN.md"]
    skills = claude_dir / "skills"
    if skills.is_dir():
        links += sorted(p for p in skills.iterdir() if p.is_symlink())
    if not any(p.is_symlink() for p in links[:2]):
        print("  [WARN] no activation links in ~/.claude, so install has not run here")
        return 0, 0, 0, 1
    for link in links:
        if not link.is_symlink():
            continue
        if link.exists():
            passed += 1
        else:
            failed += 1
            print(f"  [FAIL] {link} points at {os.readlink(link)}, which does not exist. "
                  f"Run `olivercode install` from the OliverCode checkout to re-point it")
    if not failed:
        print(f"  [OK] all {passed} activation links resolve")
    return passed, failed, 0


SUITE_STALE_DAYS = 2


def role_line() -> str:
    """The line install and health print: a maintainer's settings name an engineBranch, and any other install is a user's (#1596)."""
    if branch := setting("engineBranch"):
        return f"This install is a maintainer: engineBranch is {branch}, so maintain tests OliverCode and a drain files its faults"
    return "This install is a user: no engineBranch is set, so maintain neither tests OliverCode nor files its faults"


def suite_record_path() -> Path:
    """Where the daily job writes the clean-clone suite's record (maintain.check_suite)."""
    return failure_log.home() / "clean-clone-suite.json"


def _check_clean_clone_suite(record: Path | None = None, now: float | None = None, head: str | None = None) -> tuple[int, int, int]:
    """The clean-clone suite must have passed on a commit within two days (#977). A failed record names its failing modules, and a
    stale one means the daily job has not run. A machine with no record yet is skipped, since the job has not run there. A record
    for a commit other than this checkout's says nothing about the installed version, so it is named and not counted (#1283).
    A user's install runs no suite, so it is asked for no result (#1596)."""
    if not setting("engineBranch"):
        return 0, 0, 0
    print("\nClean-clone suite:")
    path = record or suite_record_path()
    if not path.is_file():
        print("  [INFO] no clean-clone run recorded yet; the daily job runs it")
        return 0, 0, 0
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        print(f"  [FAIL] {path} does not parse; run `olivercode maintain --fix` to rewrite it")
        return 0, 1, 0
    commit = data.get("commit") or "unknown"
    here = gitfiles.out(OC_ROOT, "rev-parse", "HEAD").strip() if head is None else head
    if here and commit != "unknown" and commit != here:
        print(f"  [INFO] the saved clean-clone result is for commit {commit[:8]} and this checkout is at {here[:8]}, so it is not counted; the daily job records a new one")
        return 0, 0, 1
    if data.get("exit"):
        print(f"  [FAIL] the clean-clone suite failed on commit {commit}: {', '.join(data.get('failed') or ['no module was named'])}")
        return 0, 1, 0
    age = ((time.time() if now is None else now) - data.get("at", 0)) / 86400
    if age > SUITE_STALE_DAYS:
        print(f"  [FAIL] the clean-clone suite last ran {age:.1f} days ago on commit {commit}; run `olivercode maintain --fix` or check the daily job")
        return 0, 1, 0
    print(f"  [OK] the clean-clone suite passed on commit {commit}: {data.get('tests', 0)} tests, {age:.1f} days ago")
    return 1, 0, 0


def _check_install_settings() -> tuple[int, int, int]:
    """One INFO line for a setting that holds a drain back: an install on a branch other
    than main with no engineBranch. It does not fail health, since a branch can be
    deliberate; the line names the setting to change.
    A maintainer then gets one canary landing check: the quick gates and a short test sample, so a
    computer that cannot land says so in a minute. A failure is an INFO line naming the test, the
    likely cause and the story to file, and health stays clean."""
    here = gitfiles.out(OC_ROOT, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if here and here not in ("main", "HEAD") and not setting("engineBranch"):
        print(f"  [INFO] this install is on {here} and engineBranch is not set, so a drain of the engine repo lands only from main; set engineBranch in olivercode.local.json to the branch a maintainer lands on")
    if not setting("engineBranch"):
        return 0, 0, 0
    return _check_maintainer(_canary_landing())


def _canary_landing() -> tuple[int, int, int]:
    """The quick gates and a short test sample: a computer that cannot land says so."""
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
            text = done.stdout + done.stderr
            failing = re.findall(r"^(?:FAIL|ERROR): (\S+ \(\S+\))", text, re.M)
            what = ", ".join(failing) or f"the {name} gate"
            print(f"  [INFO] this computer cannot land: {what} fails here. The likely cause "
                  f"is a path, setting or tool that differs on this computer; "
                  f"file a story to fix {what}")
            return 0, 0, 1
    print(f"  [OK] this computer can land: the {', '.join(gates)} gates "
          f"and {', '.join(sample)} pass")
    return 1, 0, 0


def _check_health_settings() -> tuple[int, int, int]:
    """The install settings lines, then the validation advice, which only health prints."""
    result = _check_install_settings()
    _advise_validation_turns()
    return result


def _advise_validation_turns() -> None:
    """INFO lines for each pinned limit, validationTurns and maxBuilders. A pin a run
    adjusted says the pin, the number used, why and how to fix it. A fixed pin says,
    from the last 7 days of validation rows and the hour's GitHub points, that the
    machine had room for one more (validations waited 20 minutes in all, the load
    stayed under the core count, over half the points left) or was overloaded (the
    load stayed over the core count or under half the points left), and the number
    to set. Nothing prints for an unpinned limit."""
    from lib import agent_loop, gh_budget  # noqa: PLC0415
    day = time.time() - 7 * 86400
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(day))
    rows = [r for r in agent_loop.run_log_rows()
            if r.get("check") == "validation" and str(r.get("at", "")) >= since]
    loads = [r["load"] for r in rows if isinstance(r.get("load"), (int, float))]
    cores = os.cpu_count() or 1
    points = gh_budget.points_reading()
    left = points["remaining"] / points["limit"] if points.get("limit") else None
    waited = sum(r.get("waited") or 0 for r in rows)
    over = bool(loads) and min(loads) > cores
    spent = left is not None and left < 0.5
    roomy = bool(loads) and max(loads) < cores and left is not None and left > 0.5
    for name in agent_loop.LIMITS:
        pin = agent_loop.pin_of(name)
        head = f"  [INFO] {name} is pinned at {pin} and fixed, and the machine"
        if pin is None:
            continue
        if not agent_loop.is_fixed(name):
            if note := agent_loop.limit_note(name):
                print(f"  [INFO] {note}")
        elif pin > 1 and (over or spent):
            why = (f"the load stayed above {cores} cores" if over
                   else f"GitHub has {left:.0%} of this hour's points left")
            print(f"{head} was overloaded: {why}; set it to {pin - 1}")
        elif waited >= 1200 and roomy and pin < agent_loop.ceiling(name):
            print(f"{head} had room for more: validations waited {waited // 60} minutes "
                  f"in 7 days and the load stayed under {cores} cores; set it to {pin + 1}")


def _check_error_epic(repos: list[tuple[str, Path]]) -> tuple[int, int, int]:
    """A repo with a backlog config must have an errorEpic that is not deleted, so bug intake can file bugs.

    Checks each repo's errorEpic: if set, verify it exists and is open or closed. If deleted or unset,
    prints a failing line naming the repo, the epic number, and the config file to fix."""
    from lib.intake import epic_of  # noqa: PLC0415

    print("\nBacklog error epics:")
    if not repos:
        print("  [INFO] no repos to check for error epics")
        return 0, 0, 0

    passed = failed = 0
    for name, repo in repos:
        if not has_backlog_config(repo):
            continue
        cfg = backlog_config(repo)
        epic = cfg.get("errorEpic")
        if not isinstance(epic, int):
            config_file = repo / (BACKLOG_CONFIG if (repo / BACKLOG_CONFIG).is_file() else LOCAL_BACKLOG_CONFIG)
            print(f"  [FAIL] {repo.name} has no errorEpic set — add the errorEpic key to {config_file}")
            failed += 1
            continue

        result = epic_of(repo, OC_ROOT, asked={})
        if result is None:
            config_file = repo / (BACKLOG_CONFIG if (repo / BACKLOG_CONFIG).is_file() else LOCAL_BACKLOG_CONFIG)
            print(f"  [FAIL] {repo.name}'s errorEpic #{epic} could not be checked — set the errorEpic key to an open epic's issue number in {config_file}")
            failed += 1
        elif result[2] == "deleted":
            config_file = repo / (BACKLOG_CONFIG if (repo / BACKLOG_CONFIG).is_file() else LOCAL_BACKLOG_CONFIG)
            print(f"  [FAIL] {repo.name}'s errorEpic #{result[1]} is deleted — set the errorEpic key to an open epic's issue number in {config_file}")
            failed += 1
        elif result[2] not in ("open", "closed"):
            print(f"  [INFO] {repo.name}'s errorEpic #{result[1]} could not be read — skipping")
        else:
            print(f"  [OK] {repo.name}'s errorEpic #{result[1]} exists")
            passed += 1

    if not failed and passed:
        return passed, 0, 0
    return passed, failed, 0


STATE_KEYS = ("stateEntries", "stateBytes", "stateLogBytes")
MIB = 1024 * 1024
GIB = 1024 * MIB
TEMP_LINE = "temp folder "  # each temp folder line starts with it, so maintain can tell its warnings from the others (#1638)


def state_limits(root: Path | None = None) -> dict:
    """The state folder's ceilings in docs/LIMITS.json (#997). A key the file lacks reads as None, which switches its check off."""
    data = read_limits(root or OC_ROOT)
    return {key: data.get(key) for key in STATE_KEYS}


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


def _check_state_folder(home: Path | None = None, limits: dict | None = None, hint: bool = True) -> tuple[int, int, int]:
    """The OliverCode home holds no more entries or bytes than docs/LIMITS.json allows (#997). Over a limit it fails and names the
    nightly job, `maintain --fix`, which clears the locks, dead output and oversized logs that grow the folder. The daily run is that job, so it passes `hint` False."""
    print("\nState folder:")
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
    if over:
        print(f"  [FAIL] {text}, over the limit in docs/LIMITS.json: {'; '.join(over)}"
              + (". Run `olivercode maintain --fix` to clear what is not live" if hint else "."))
        return 0, 1, 0
    print(f"  [OK] {text}, within the limit in docs/LIMITS.json")
    return 1, 0, 0


SPOTLIGHT_WAIT = 30  # seconds a probe file has to appear in Spotlight


def _check_temp_folder(*bases: str) -> tuple[int, ...]:
    """The entries and bytes of /tmp, which holds the run folders, and of the user temp folder, one line each with its most common name prefixes.
    Over run_scope's TEMP_ENTRIES or TEMP_BYTES a line warns. `bases` names other folders to read (#1617, #1638)."""
    print("\nTemp folders:")
    folders = {os.path.realpath(f): f for f in bases or (run_scope.BASE, run_scope.user_temp())}.values()  # off macOS both can be one folder
    warned = 0
    for where in folders:
        entries, size, prefixes = run_scope.temp_folder(where)
        common = ", ".join(f"{name} ({n})" for name, n in prefixes) or "none"
        text = f"{TEMP_LINE}{where} holds {entries} entries and {size / GIB:.1f} GB; most common prefixes: {common}"
        if entries > run_scope.TEMP_ENTRIES or size > run_scope.TEMP_BYTES:
            warned += 1
            print(f"  [WARN] {text}, past {run_scope.TEMP_ENTRIES} entries or {run_scope.TEMP_BYTES // GIB} GB. `olivercode maintain --fix` removes "
                  "old run folders and old test leftovers, and the other entries are yours to clear")
        else:
            print(f"  [OK] {text}")
    if not bases and sys.platform == "darwin" and (tree := placement.config().worktrees).is_dir():
        # Spotlight finding a probe file here means it indexes the run folders and adds load
        probe, end = tree / f"oc-spotlight-probe-{uuid.uuid4().hex}", time.time() + SPOTLIGHT_WAIT
        probe.touch()
        try:
            ask = ["mdfind", "-onlyin", str(tree), "-name", probe.name]
            while not (hit := subprocess.run(ask, capture_output=True, text=True).stdout.strip()) \
                    and time.time() < end:
                time.sleep(1)
        finally:
            probe.unlink(missing_ok=True)
        if hit:
            warned += 1
            print(f"  [WARN] Spotlight indexes {tree}. In System Settings, Spotlight, "
                  "Search Privacy, add the Developer folder")
    return len(folders) - warned, 0, 0, warned


def _check_git_identity() -> tuple[int, int, int]:
    """The git user.name and user.email must be set, and the name should match the signed-in GitHub account (#2583).

    Reads only the OliverCode checkout's identity, not each managed repo's local user.name.
    shortcut: OliverCode identity only, upgrade to check managed repos if needed.
    """
    import subprocess

    print("\nGit identity:")

    git_name = None
    git_email = None
    try:
        git_name = gitfiles.out(OC_ROOT, "config", "user.name").strip()
    except (FileNotFoundError, OSError):
        pass

    try:
        git_email = gitfiles.out(OC_ROOT, "config", "user.email").strip()
    except (FileNotFoundError, OSError):
        pass

    if not git_name or not git_email:
        print(f"  [INFO] commits will fall back to the operating-system account name; set both git config user.name and user.email")
        return 0, 0, 0

    github_login = None
    try:
        result = subprocess.run(["gh", "auth", "status", "--show-token"], capture_output=True, text=True, timeout=5)
        if result.returncode == 0 and "Logged in to" in result.stderr:
            for line in result.stderr.split("\n"):
                if line.startswith("Logged in to github.com as "):
                    github_login = line.replace("Logged in to github.com as ", "").strip()
                    break
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        pass

    if github_login is None:
        return 0, 0, 0

    if git_name.lower() != github_login.lower():
        print(f"  [INFO] git user.name is '{git_name}' but the signed-in GitHub account is '{github_login}'; set git config user.name to match")
        return 0, 0, 0

    return 0, 0, 0
