"""Launcher commands `install` and `uninstall`: link this checkout into ~/.claude and back out again."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import plistlib
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlparse

from lib import launchd
from lib import live_copy as _live_copy
from lib.local_config import claude_dir as _claude_dir
from lib.local_config import DEFAULTS, OC_ROOT, design_file, local_path, private_repos, setting, voice_file

from lib import claude_settings as _claude_settings
from lib import agent_loop, cmd_guide, failure_log, placement, repo_repair, repo_state
from lib.cli import COMMANDS, first_sentence
from lib.health_checks import (AUTO_COMPACT_KEY, AUTO_COMPACT_RECORD, AUTO_COMPACT_WINDOW, auto_compact_record, compaction_choices,
                               low_window, low_window_note, role_line)
from lib import queue_shim as _queue_shim
from lib import repo_gates as _repo_gates
from lib.skills_catalog import skill_dirs
from lib.skill_links import broken_links as _broken_links


BACKUP_SUFFIX = ".pre-olivercode"


def _backups(path: Path) -> list[Path]:
    """Install's backups of path, oldest first: `<name>.pre-olivercode`, then `.2`, `.3`..."""
    if not path.parent.is_dir():
        return []
    found = []
    for b in path.parent.iterdir():
        if not b.name.startswith(path.name + BACKUP_SUFFIX):
            continue
        rest = b.name[len(path.name + BACKUP_SUFFIX):]
        if rest == "" or (rest[:1] == "." and rest[1:].isdigit()):
            found.append((int(rest[1:]) if rest else 1, b))
    return [b for _, b in sorted(found)]


INSTALL_RECORD = ".olivercode-install.json"
CITY_SHORTCUT = "OliverCode City.html"
CITY_SHORTCUT_WEBLOC = "OliverCode City.webloc"  # the shortcut before #1372: macOS refuses to open a web link to a local file, so update replaces it

# The first install's closing text: how work runs, the first steps and the habits that keep it cheap, in 20 lines at most (#972, #991).
INTRODUCTION = """How OliverCode works
  You work in one thread and say what you want. Each request becomes a story on the repo's board.
  `olivercode dispatch N` or `olivercode drain REPO` builds a story in one fresh headless Claude session, and the runner validates it and lands it for you.
  The thread that started a run is the one to steer it. `olivercode status` answers status from any thread or terminal at no token cost.

First steps, in order
  1. Set up your repos: say "set up OliverCode" in Claude Code, and the olivercode-adoption skill takes you through it
  2. Find your repos: olivercode discover --root <folder holding your repos>
  3. Check this machine: olivercode health
  4. File your first story: say what you want in Claude Code, then build it with `olivercode dispatch N` or `olivercode drain REPO`. The one-story rule is stated in `CLAUDE.md`.

Using it well
""" + "\n".join(f"  {habit}" for habit in cmd_guide.USING_IT_WELL) + """
Run `olivercode guide` for the full overview."""

# Install cannot sign the owner in or set their git identity, and a session or a pipe never reaches the board step that checks gh (#1509).
OWNER_STEPS = """Steps only you can take, which install cannot do for you (skip any you have done)
  gh auth login                              sign in to GitHub
  gh auth refresh -s project                 add the project scope the board needs
  claude                                     sign in to Claude Code, then exit
  git config --global user.name "Your Name"
  git config --global user.email "<your email>\""""


def closing_lines(oc_root: Path) -> str:
    """Install's last lines on every install: the status steps from `olivercode guide status` and a pointer to the adoption skill (#1059)."""
    steps = "\n".join(f"  {step}" for step in cmd_guide.status_steps(oc_root))
    return f"""Follow a run from a terminal (`olivercode guide status` prints these steps again)
{steps}

Walk through the rest of setup: say "set up OliverCode" in Claude Code, and the olivercode-adoption skill takes you through it."""


RULE_LINKS = {"CLAUDE.md": Path("CLAUDE.md"), "VOICE.md": Path("docs") / "VOICE.md", "DESIGN.md": Path("docs") / "DESIGN.md"}


def _managed_links(oc_root: Path) -> dict[str, Path]:
    """Each link install makes, as its path under ~/.claude -> its source relative to the checkout."""
    links = dict(RULE_LINKS)
    for skill in skill_dirs(oc_root / "skills"):
        links[f"skills/{skill.name}"] = Path("skills") / skill.name
    return links


def override_dir() -> Path:
    """This device's skill overrides, `~/.olivercode/skills`, outside every checkout."""
    from lib import failure_log  # the home folder is shared with the other local state
    return failure_log.home() / "skills"


def wanted_skills(oc_root: Path) -> dict[str, Path]:
    """Each skill name -> the folder ~/.claude/skills links to: an override wins over the shipped skill."""
    wanted = {skill.name: skill for skill in skill_dirs(oc_root / "skills")}
    over = override_dir()
    if over.is_dir():
        for folder in sorted(over.iterdir()):
            if folder.is_dir() and not folder.name.startswith("."):
                wanted[folder.name] = folder
    return wanted


def _is_managed(link: Path, oc_root: Path) -> bool:
    """True for a link into this checkout's skills or into the override folder: install wrote it, so install may move it."""
    target = link.resolve()
    return any(target.is_relative_to(base.resolve()) for base in (oc_root / "skills", override_dir()))


def _load_record(claude_dir: Path) -> dict | None:
    """The install record as a dict. None when no install has written one; an unreadable record counts as empty."""
    path = claude_dir / INSTALL_RECORD
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_record(claude_dir: Path) -> dict | None:
    """The links the last install wrote, as path under ~/.claude -> stored target. None when no install has written a record."""
    record = _load_record(claude_dir)
    links = (record or {}).get("links", {})
    return None if record is None else links if isinstance(links, dict) else {}


# shortcut: only these files and definitions count as install code, with the hook registrations in claude_settings; add one when install sets up something from it
SETUP_FILES = ("scripts/lib/cmd_install.py", "scripts/lib/claude_settings.py", "scripts/lib/queue_shim.py", "scripts/lib/launchd.py")
# Files that change for other reasons too, so only the definitions install writes from count: the compaction window and the scheduled jobs.
SETUP_DEFINITIONS = {"scripts/lib/health_checks.py": ("AUTO_COMPACT_KEY", "AUTO_COMPACT_WINDOW"),
                     "scripts/lib/maintain.py": ("LABEL", "job_python", "plist"),
                     "scripts/lib/cmd_ghreplay.py": ("LABEL", "plist")}


def _definitions(path: Path, names: tuple[str, ...]) -> str:
    """The source of the module-level assignments and functions in path that names lists."""
    source = path.read_text(encoding="utf-8") if path.is_file() else ""
    return "\n".join(ast.get_source_segment(source, node) for node in ast.parse(source).body
                     if any(getattr(t, "id", getattr(t, "name", None)) in names for t in getattr(node, "targets", [node])))


def setup_stamp(oc_root: Path) -> str:
    """A digest of what install sets up from this checkout: SETUP_FILES, SETUP_DEFINITIONS and the names of the shipped skills (#1824)."""
    digest = hashlib.sha256()
    for path in (oc_root / name for name in SETUP_FILES):
        digest.update(hashlib.sha256(path.read_bytes() if path.is_file() else b"").digest())
    for name, names in SETUP_DEFINITIONS.items():
        digest.update(hashlib.sha256(_definitions(oc_root / name, names).encode()).digest())
    digest.update("\n".join(skill.name for skill in skill_dirs(oc_root / "skills")).encode())
    return digest.hexdigest()


def install_is_behind(claude_dir: Path, oc_root: Path) -> bool:
    """True when an install record exists and its stamp is not this checkout's, as after a record from a release that wrote none (#1824)."""
    record = _load_record(claude_dir)
    return record is not None and record.get("stamp") != setup_stamp(oc_root)


WALKTHROUGH = "Ask Claude for a walkthrough of these, or run `olivercode guide tour` for every feature and setting."


def shipped_features(oc_root: Path) -> dict[str, dict[str, str]]:
    """Each command, skill and mode this checkout ships, by kind: name -> the one line `olivercode guide tour` gives it (#1825)."""
    commands: dict[str, str] = {}
    for cmd, desc in COMMANDS:
        commands.setdefault(cmd.split()[1], first_sentence(desc))
    return {"commands": commands, "skills": dict(cmd_guide.skill_triggers(oc_root)),
            "modes": {name.rstrip(":"): line for name, line in cmd_guide.MODE_LINES.items()}}


def new_features(claude_dir: Path, shipped: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """What the checkout ships that the install record does not hold, by kind. A first install has no record and names nothing. A record
    from a release that kept no names knew every command and the skills it linked, and no mode."""
    record = _load_record(claude_dir)
    if record is None:
        return {}
    known = record.get("shipped") or {"commands": shipped["commands"], "modes": {},
                                      "skills": {k.removeprefix("skills/") for k in _read_record(claude_dir) if k.startswith("skills/")}}
    return {kind: {name: line for name, line in lines.items() if name not in known.get(kind, ())} for kind, lines in shipped.items()}


def new_features_text(features: dict[str, dict[str, str]]) -> str:
    """The section install prints for what it brought: each new mode with how to ask for it, then each new skill and command. Empty when nothing is new."""
    if not any(features.values()):
        return ""
    out = ["New in this OliverCode"]
    for kind, title in (("modes", "Modes, and how to ask for each"), ("skills", "Skills"), ("commands", "Commands")):
        if features.get(kind):
            out += [f"  {title}"] + [f"    {name}: {line}" for name, line in features[kind].items()]
    return "\n".join(out + ["", WALKTHROUGH])


def _write_record(claude_dir: Path, links: dict[str, str], stamp: str = "", shipped: dict | None = None) -> None:
    path = claude_dir / INSTALL_RECORD
    tmp = path.with_name(path.name + ".tmp")
    data = {"links": links, **({"stamp": stamp} if stamp else {}), **({"shipped": shipped} if shipped else {})}
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def _desktop() -> Path:
    return Path.home() / "Desktop"


def _webloc_opens_city(path: Path) -> bool:
    """True when a .webloc's plist URL points at city.html. An unreadable file is not the shortcut."""
    try:
        url = plistlib.loads(path.read_bytes()).get("URL")
    except Exception:  # any malformed plist, however it fails, is not the shortcut
        return False
    return isinstance(url, str) and Path(unquote(urlparse(url).path)).name == "city.html"


def _remove_city_shortcut(claude_dir: Path) -> None:
    """Remove the City shortcut an earlier install added (#1363). It acts only when the install record says install added it, and
    only on the link to city.html or the older .webloc that opens city.html; any other file of the owner's stays (#1560)."""
    if (_load_record(claude_dir) or {}).get("city_shortcut") is not True:
        return
    desktop = _desktop()
    link = desktop / CITY_SHORTCUT
    if link.is_symlink() and Path(os.readlink(link)).name == "city.html":
        link.unlink()
        print(f"  [REMOVED] ~/Desktop/{CITY_SHORTCUT}")
    legacy = desktop / CITY_SHORTCUT_WEBLOC
    if legacy.is_file() and _webloc_opens_city(legacy):
        legacy.unlink()
        print(f"  [REMOVED] ~/Desktop/{CITY_SHORTCUT_WEBLOC}")


def _dangling_from_install(claude_dir: Path, oc_root: Path) -> set[str]:
    """The links under ~/.claude that dangle and that an OliverCode install wrote, as after the
    checkout moved. A dangling link alone proves nothing: it may point at a drive that is not
    mounted. The install record decides when there is one. For an install made before the
    record existed, two or more of install's links must dangle into the same folder, laid out
    the way a checkout is."""
    record = _read_record(claude_dir)
    managed = _managed_links(oc_root)
    dangling = {k: claude_dir / k for k in managed
                if (claude_dir / k).is_symlink() and not (claude_dir / k).exists()}
    if record is not None:
        return {k for k, link in dangling.items() if os.readlink(link) == record.get(k)}
    bases = {}
    for k, link in dangling.items():
        rel = managed[k]
        stored = Path(os.readlink(link))
        stored = stored if stored.is_absolute() else link.parent / stored
        if stored.parts[-len(rel.parts):] == rel.parts:
            bases[k] = Path(*stored.parts[:-len(rel.parts)])
    counts = {b: list(bases.values()).count(b) for b in bases.values()}
    return {k for k, b in bases.items() if counts[b] >= 2}


def real_home() -> bool:
    """True on a Mac when HOME is the real home folder, so a test or a relocated HOME never loads or removes a job."""
    return sys.platform == "darwin" and Path.home().resolve() == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def _unused(path: Path, sep: str) -> Path:
    """path, or path plus `sep` and the first number from 2 up that is free (a link that dangles still counts as taken)."""
    found, n = path, 1
    while found.exists() or found.is_symlink():
        n += 1
        found = path.with_name(f"{path.name}{sep}{n}")
    return found


class Job(NamedTuple):
    """A job install schedules, with the words install, health and the session start check say about it (#1597)."""
    name: str
    module: object  # holds LABEL and schedule()
    command: str  # `olivercode <command> --schedule` loads it
    by_hand: str  # what to run where nothing can be scheduled
    when: str
    changes: str
    stops: str  # what stops working without it


def install_jobs() -> tuple[Job, ...]:
    from lib import cmd_ghreplay, maintain
    return (
        Job("GitHub replay job", cmd_ghreplay, "gh-limit", "gh-limit replay", "every 10 minutes",
            "Sends the GitHub writes queued during a rate limit, such as issues, comments and board cards, and deletes each from the queue "
            "once sent. One that keeps failing moves to your owner queue, and the report is saved in ~/.olivercode/gh-queue-report.txt",
            "GitHub writes queued during a rate limit are never sent"),
        Job("daily maintenance job", maintain, "maintain", "maintain --fix", "daily at 06:30",
            "Deletes merged local branches, merged and clean worktrees, records of worktrees whose folder is gone, identical numbered sync "
            "copies, the jobs of removed commands, and stale locks, unread files, old log lines and 14 day old land logs in ~/.olivercode. Deletes "
            "clean base worktrees a drain left, once unchanged for 3 days. Runs the cache cleanup of each tool named in clearToolCaches. "
            "Deletes merged story branches on origin only when deleteMergedRemoteBranches is true. Fast-forwards a clean OliverCode checkout, "
            "reruns install when a link in ~/.claude is broken, archives older sync copies, moves .git out of synced folders, downloads git files iCloud evicted, "
            "resets an absolute core.hooksPath and updates your owner queue. A maintainer's install also runs OliverCode's tests. "
            "Only when dailyRepoChanges is true, which is off by default: fast-forwards each clean adopted repo, commits setup and hook repairs "
            "in each adopted repo without pushing them and files their repair story, and a fresh Claude session reads new failures and confirmed "
            "slowdowns. The job then files or reopens bug stories on GitHub, files a story for a regression or comments on the open story that "
            "covers it, puts a line about that slowdown in your owner queue and closes each epic whose sub-issues are all closed. "
            "Turn the job off with `olivercode maintain --unschedule`",
            "branches, worktrees and logs pile up, a clean OliverCode checkout stops updating itself and, with dailyRepoChanges on, new "
            "failures are not filed as bugs and slowdowns are not reported"),
    )


def _schedule_jobs() -> None:
    """Load each job of install_jobs (#704, #1395) and list it with when it runs and what it changes. Jobs load only on a Mac and only
    for the real home folder, so a test or a relocated HOME never loads one. Off macOS it lists what to run by hand (#1597)."""
    if not launchd.supported():
        print("  [JOB] No job was scheduled, because scheduling uses launchd, which only macOS has. Run these by hand:")
        for job in install_jobs():
            print(f"        `olivercode {job.by_hand}`, {job.when}. {job.changes}")
            print(f"        `olivercode {job.command} --schedule` prints the crontab line that does this for you")
    elif real_home():
        for job in install_jobs():
            if launchd.is_removed(job.module.LABEL):  # the user ran its unschedule command, so install leaves it off (#1609)
                print(f"  [JOB] {job.name} is off, because you removed it. Turn it back on with `olivercode {job.command} --schedule`")
                continue
            # `maintain --fix` runs install from inside its own job, and reloading that job would kill the run
            own = os.environ.get("XPC_SERVICE_NAME") == job.module.LABEL
            state = ("is running this install" if own else "loaded" if job.module.schedule(True) == 0
                     else f"failed; run `olivercode {job.command} --schedule`")
            print(f"  [JOB] {job.name} {state}")
            print(f"        Runs {job.when}. {job.changes}")
    _removed_callers(Path.home() / ".claude" / "scheduled-tasks", launchd.agents_dir(Path.home()))


REMOVED_JOBS = tuple("com.olivercode." + name for name in ("city", "workmap", "idle-sessions", "review", "gap-sweep", "burndown", "sweep", "lessons", "fleet-sync", "issues-page", "board-sweep"))


# Each launcher command an older release had, with what replaces it.
REMOVED_COMMANDS = {
    "board groom": "a heads down run grooms the board before its first drain, and a board sweep through the backlog skill reports the rest",
    "board sync":"closing a story with the backlog skill sets its card, and a board sweep reports the rest",
    "conform": "`olivercode health` checks this machine and the hooks of your private repos",
    "decisions": "`olivercode owner done ID --answer` records an answer to a queued question, and the saved records stay",
    "fleet-sync": "nothing pulls or pushes your repos for you, so run git pull and git push in each",
    "gated": "put the check in front of the command in your own job, as `CHECK && COMMAND`",
    "init-fleet": "name your private repos under privateRepos in olivercode.local.json",
    "queue": "validation runs directly and maxBuilders in olivercode.local.json limits the load. "
             "A validate.sh that still looks for validate-queue says so and runs without it",
    "rule": "put the check in the repo's own validation script and remove the line that runs rule check. owner-rules.json is no longer read",
    "run": "`olivercode dispatch N` or `olivercode drain REPO` builds a story",
}


REMOVED_CALL = re.compile(r"\bolivercode\s+(" + "|".join(re.escape(name) for name in REMOVED_COMMANDS) + r")\b")


def _removed_callers(tasks_dir: Path, agents_dir: Path) -> None:
    """Name each scheduled task and launch agent of the user that calls a removed command through olivercode, with its replacement (#1728).
    Read only: a file that cannot be read is named as not checked, and install goes on."""
    texts = []  # (name, text) for each task and agent that could be read
    for skill in sorted(tasks_dir.glob("*/SKILL.md")) if tasks_dir.is_dir() else []:
        try:
            texts.append((skill.parent.name, skill.read_text(encoding="utf-8", errors="replace")))
        except OSError as error:
            print(f"  [NOT CHECKED] {skill} could not be read ({error.strerror or error}), so install did not check it for removed commands")
    for plist in sorted(agents_dir.glob("*.plist")) if agents_dir.is_dir() else []:
        try:
            data = plistlib.loads(plist.read_bytes())
        except (OSError, ValueError):
            print(f"  [NOT CHECKED] {plist} could not be read, so install did not check it for removed commands")
            continue
        job = data if isinstance(data, dict) else {}
        texts.append((str(job.get("Label", plist.stem)), " ".join(str(a) for a in job.get("ProgramArguments", []))))
    for name, text in texts:
        for command in dict.fromkeys(REMOVED_CALL.findall(text)):
            print(f"  [REMOVED CALL] {name} runs `olivercode {command}`, which this release removed. {REMOVED_COMMANDS[command]}")


def _dead_shim(path: Path) -> bool:
    """True for a validate-queue file an older release wrote, once the script it runs is gone."""
    try:
        words = [] if path.is_symlink() else shlex.split(path.read_text(encoding="utf-8"), comments=True)
    except (OSError, ValueError):
        return False
    return len(words) == 4 and words[:2] == ["exec", "python3"] and words[2].endswith("/validate_queue.py") and not Path(words[2]).exists()


def _remove_old_shim() -> None:
    """Remove an older release's dead validate-queue file and each dead one it had set aside, put back the newest file set aside
    that is not one, and name each removed command with its replacement. No dead file is left, so a later install is silent (#1595)."""
    shim = Path.home() / ".local" / "bin" / "validate-queue"
    if not _dead_shim(shim):
        return
    shim.unlink()
    kept = []
    for backup in _backups(shim):
        if _dead_shim(backup):  # a moved checkout's reinstall set its own earlier shim aside
            backup.unlink()
        else:
            kept.append(backup)
    if kept:
        kept[-1].rename(shim)
    print("  [REMOVED] ~/.local/bin/validate-queue" + (", and the file it had replaced is back" if kept else ""))
    print("  Commands this release removed, and what replaces each:")
    for name, replacement in REMOVED_COMMANDS.items():
        print(f"    olivercode {name}: {replacement}")


def close_fleet_sync_items() -> list[int]:
    """Mark each open owner item the removed fleet-sync command queued as done, with the reason. Returns the ids it closed."""
    from lib import cmd_owner
    closed = [i["id"] for i in cmd_owner.items() if i["status"] == "open" and i.get("session") == "fleet-sync"]
    for item_id in closed:
        cmd_owner.close(item_id, "fleet-sync was removed, so nothing brings this repo level any more")
    if closed:
        print(f"  [QUEUE] closed {len(closed)} owner item(s) that a removed command had queued")
    return closed


def _defined_labels() -> list[str]:
    """The labels of the jobs this code creates."""
    from lib import cmd_ghreplay, cmd_version, maintain
    return [m.LABEL for m in (cmd_ghreplay, cmd_version, maintain)]


def _checkout_job_labels(oc_root: Path, folder: Path) -> list[str]:
    """The labels of com.olivercode.* plists in folder whose command runs this checkout's scripts/olivercode."""
    launchers = {str(oc_root / "scripts" / "olivercode"), str(oc_root.resolve() / "scripts" / "olivercode")}
    found = []
    for plist in sorted(folder.glob("com.olivercode.*.plist")) if folder.is_dir() else []:
        args = launchd.job_arguments(plist)
        if launchers & {str(a) for a in args}:
            found.append(plist.name[:-len(".plist")])
    return found


def _boot_out(folder: Path, labels, run) -> list[str]:
    gone = []
    for label in dict.fromkeys(labels):
        plist = folder / f"{label}.plist"
        if not plist.is_file():
            continue
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
        plist.unlink(missing_ok=True)
        print(f"  [JOB] removed {label}")
        gone.append(label)
    return gone


def remove_jobs(oc_root: Path, home: Path | None = None, run=subprocess.run, stale_only: bool = False) -> list[str]:
    """Boot out and delete every com.olivercode.* launchd job this checkout can create, and any other com.olivercode.* plist
    whose command runs this checkout's scripts/olivercode (a job from a newer or older version). Returns the labels it removed (#1272).
    With stale_only, a job this code defines stays and only the others go, which is what install does (#1284).
    Cron and systemd entries are never written by this code, so there is nothing to remove off macOS."""
    if not launchd.supported():
        return []
    folder = launchd.agents_dir(home)
    defined = _defined_labels()
    labels = ([] if stale_only else defined) + list(REMOVED_JOBS) + _checkout_job_labels(oc_root, folder)
    return _boot_out(folder, [label for label in labels if not (stale_only and label in defined)], run)


def _retire_removed_jobs(oc_root: Path) -> None:
    """Remove the jobs of removed commands, and any other job of this checkout the code no longer defines, under the same real-home rule as the scheduled jobs."""
    if real_home():
        remove_jobs(oc_root, stale_only=True)


def owner_terminal() -> bool:
    """True when the owner runs install in their own terminal: a terminal on both ends and no Claude Code session
    around it. A session, a pipe or a scheduled job is not the owner."""
    agent = any(os.environ.get(v) for v in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"))
    return sys.stdin.isatty() and sys.stdout.isatty() and not agent


def _install_automode(settings_path: Path) -> bool:
    """Write the handoff autoMode rules for the owner, or print them for the owner to add. Returns True on a failure."""
    block = _claude_settings.automode_block()
    if not owner_terminal():
        try:
            current = json.loads(settings_path.read_text()) if settings_path.is_file() and settings_path.read_text().strip() else {}
        except (OSError, ValueError):
            current = {}
        if _claude_settings.automode_missing(current):
            print("  [OWNER] autoMode rules for session handoffs not written, since only you running install in a terminal writes them.")
            print("          Run `olivercode install` yourself, or add this at the top level of ~/.claude/settings.json:")
            print("\n".join("          " + line for line in block.splitlines()))
        else:
            print("  [ALREADY] autoMode rules in ~/.claude/settings.json")
        return False
    try:
        result, backup = _claude_settings.install_automode(settings_path)
    except ValueError as exc:
        print(f"  [FAIL] autoMode rules not written to ~/.claude/settings.json ({exc})")
        return True
    print(f"  [{result.upper()}] autoMode rules in ~/.claude/settings.json" + (f" (previous settings kept at {backup})" if backup else ""))
    return False


AUTO_MEMORY_RECORD = "auto-memory.json"  # in the OliverCode home: install set autoMemoryEnabled false, so uninstall takes out only that (#1686)


def _auto_memory_added() -> bool:
    """True when the install record in the OliverCode home says install set autoMemoryEnabled false."""
    try:
        return json.loads((failure_log.home_path() / AUTO_MEMORY_RECORD).read_text()).get("added") is True
    except (OSError, ValueError, AttributeError):
        return False


def _record_auto_memory() -> None:
    """Record that install set autoMemoryEnabled false, so uninstall takes out only that, and say so and how to turn it back on (#1686)."""
    (failure_log.home() / AUTO_MEMORY_RECORD).write_text(json.dumps({"added": True}) + "\n")
    print("  [SET] autoMemoryEnabled false in ~/.claude/settings.json: sessions read this checkout's memory, not auto memory. "
          'To turn auto memory back on, set "autoMemoryEnabled": true there.')


def _auto_memory_plan(oc_root: Path, claude_dir: Path) -> bool:
    """True when install may set autoMemoryEnabled false (#1686): this checkout keeps the memory sessions read, and the settings name no
    value for it. Auto memory already written under ~/.claude/projects holds the setting back, and install says how many folders hold it."""
    if not _claude_settings.keeps_memory(oc_root):
        return False
    try:
        current = _claude_settings._read(claude_dir / "settings.json")
    except (OSError, ValueError):
        return False  # install reports an unreadable file itself
    if _claude_settings.AUTO_MEMORY in current:
        print(f"  [KEPT] autoMemoryEnabled in ~/.claude/settings.json is {json.dumps(current[_claude_settings.AUTO_MEMORY])}, so install leaves it")
        return False
    held = sum(1 for d in (claude_dir / "projects").glob("*/memory") if d.is_dir() and any(f.is_file() for f in d.rglob("*")))
    if held:
        print(f"  [HELD] autoMemoryEnabled not set in ~/.claude/settings.json: {held} folder(s) under ~/.claude/projects already hold auto memory. "
              "Set it to false there yourself to stop sessions loading it.")
        return False
    return True


def _set_auto_compact(settings_path: Path) -> None:
    """Set the auto-compact window when nothing sets one or turns auto-compaction off, or move the window install set earlier, and record
    it so uninstall takes out only that. Any other choice stays and is named; a lower window also names its fix (#1749, #1758, #1816)."""
    recorded = auto_compact_record().get("window")
    choices = compaction_choices(settings_path.parent)
    if choices and choices != [f"{AUTO_COMPACT_KEY} {recorded}"]:
        low = low_window(settings_path.parent)
        if low is not None:
            print(f"  [KEPT] {low_window_note(low)}")
        else:
            print(f"  [KEPT] auto-compaction is already set ({', '.join(choices)}), so install leaves it")
        return
    if choices and recorded == AUTO_COMPACT_WINDOW:
        return  # the window install set is already the current one: a repeat install prints nothing and writes nothing
    _claude_settings._write(settings_path, {**_claude_settings._read(settings_path), AUTO_COMPACT_KEY: AUTO_COMPACT_WINDOW})
    (failure_log.home() / AUTO_COMPACT_RECORD).write_text(json.dumps({"window": AUTO_COMPACT_WINDOW, "at": time.time()}) + "\n")
    earlier = f", replacing {recorded} that install set earlier" if choices and recorded != AUTO_COMPACT_WINDOW else ""
    print(f"  [SET] {AUTO_COMPACT_KEY} {AUTO_COMPACT_WINDOW} in ~/.claude/settings.json{earlier}: a long chat is summarized near 250,000 tokens. "
          "To change it, set another number there, 100000 or more. A chat already running may need a restart.")


def _remove_auto_compact(settings_path: Path) -> None:
    """Take out the auto-compact window install recorded. A value changed since stays (#1749)."""
    window = auto_compact_record().get("window")
    if window is None:
        return
    try:
        current = _claude_settings._read(settings_path)
    except (OSError, ValueError):
        return  # uninstall reports an unreadable file itself
    if current.get(AUTO_COMPACT_KEY) == window:
        del current[AUTO_COMPACT_KEY]
        _claude_settings._write(settings_path, current)
        print(f"  [REMOVED] {AUTO_COMPACT_KEY} {window} from ~/.claude/settings.json")


def _prior_checkout(oc_root: Path, claude_dir: Path) -> Path | None:
    """The other checkout ~/.claude/CLAUDE.md links to, or None when the link is missing, names this checkout or names a folder that is gone."""
    link = claude_dir / "CLAUDE.md"
    if not link.is_symlink():
        return None
    prior = Path(os.path.realpath(link)).parent
    return None if prior == oc_root.resolve() or not prior.is_dir() else prior


def _inherit_local_config(oc_root: Path, claude_dir: Path) -> None:
    """A checkout with no olivercode.local.json copies the one from the checkout ~/.claude/CLAUDE.md links to, when that is another checkout (#1282).
    Runs before the links move and before anything reads the config. An existing file is never overwritten."""
    dest = local_path()
    prior = _prior_checkout(oc_root, claude_dir)
    if str(dest) == os.devnull or dest.is_file() or prior is None:
        return
    source = prior / "olivercode.local.json"
    if not source.is_file():
        return
    shutil.copyfile(source, dest)
    print(f"  [COPIED] olivercode.local.json from {prior}")


MEMORY_FOLDERS = (".claude-optimization/memory", "state")


def _inherit_memory(oc_root: Path, claude_dir: Path) -> None:
    """A checkout with no memory or state folder links to the one in the checkout ~/.claude/CLAUDE.md links to (#1554), else to the
    main checkout of the same repo (#1575), since sessions read $OC/.claude-optimization/memory and $OC/state. One copy is kept: nothing
    is copied, and a folder the checkout already holds stays as it is. A first install in the main checkout links nothing."""
    sources = [s for s in (_prior_checkout(oc_root, claude_dir), placement.main_checkout(oc_root)) if s is not None]
    for name in MEMORY_FOLDERS:
        dest = oc_root / name
        source = next((s / name for s in sources if (s / name).is_dir()), None)
        if source is None or dest.exists() or dest.is_symlink():
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(Path(os.path.realpath(source)))
        print(f"  [LINKED] {name} to {source}")


def _checkout_of(root: Path, name: str) -> Path | None:
    """The main checkout under repoRoot whose GitHub origin is the repo `name`: where a repoPaths entry points once its folder has moved (#1295)."""
    for path in sorted(placement.checkouts(root)):
        slug = repo_state.origin(path)
        if slug and slug.split("/")[1].lower() == name.lower() and not placement.is_worktree(path):
            return path
    return None


def _converge_local_config() -> list[str]:
    """Bring olivercode.local.json in line with this version (#1295). A key the version does not read is removed, a repoPaths
    entry whose folder is gone points at the checkout of that repo under repoRoot or is removed, and a list names each repo once.
    The file is copied to the backups folder before the first change. Returns one line per change, or none when nothing changed."""
    path = local_path()
    if str(path) == os.devnull or not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [f"[FAIL] {path} is not a JSON object, so it was left as it is ({exc})"]
    if not isinstance(data, dict):
        return [f"[FAIL] {path} is not a JSON object, so it was left as it is"]
    lines = []
    for key in [k for k in data if k not in DEFAULTS]:
        del data[key]
        lines.append(f"[REMOVED] {key} in olivercode.local.json: this version reads no such key")
    paths = data.get("repoPaths")
    if isinstance(paths, dict):
        root = placement.config().root
        for name, value in list(paths.items()):
            if isinstance(value, str) and Path(value).expanduser().is_dir():
                continue
            moved = _checkout_of(root, name)
            if moved:
                paths[name] = str(moved)
                lines.append(f"[MOVED] repoPaths.{name} now points at {moved}")
            else:
                del paths[name]
                lines.append(f"[REMOVED] repoPaths.{name}: no folder at {value} and no checkout of {name} under {root}")
    for key, value in list(data.items()):
        if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            continue
        seen, kept = set(), []
        for item in value:
            if item.lower() not in seen:
                seen.add(item.lower())
                kept.append(item)
        if len(kept) < len(value):
            data[key] = kept
            lines.append(f"[DEDUPED] {key}: named more than once, now listed once each ({len(value) - len(kept)} repeat(s) dropped)")
    if not lines:
        return []
    backups = failure_log.home() / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d%H%M%S")
    backup = _unused(backups / f"{path.name}.{stamp}", ".")
    shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return [*lines, f"previous olivercode.local.json kept at {backup}"]


def board_config(path: Path) -> dict | None:
    """The repo's own board config, or None. A config that is absent, still the example's, or names another owner's repo counts as
    absent, so backlog-setup writes this repo's own (#1013). A repo with no origin remote has nothing to compare, so its config stands."""
    from lib import backlog_setup
    config = backlog_setup.load_config(backlog_setup.config_path(path))
    slug = backlog_setup.origin_owner_name(path)
    if config is None or (slug is not None and f"{config['repoOwner']}/{config['repoName']}".lower() != f"{slug[0]}/{slug[1]}".lower()):
        return None
    return config


def board_step(repos: list[tuple[str, Path]]) -> str:
    """Install's board step (#994). With gh signed in and holding the project scope, it runs `backlog-setup --apply` for each repo whose
    backlog config is absent, still the example's or another owner's (#1013), names that config in the repo's CLAUDE.md and prints the board
    URL. A repo with its own valid config is left alone. Returns the line that stopped the step before any board, or "" when it ran."""
    from lib import backlog_setup
    from lib.cmd_fleet import command_backlog_setup
    from lib.health_checks import gh_ready
    problem = gh_ready()
    if problem:
        print(problem)
        return problem
    for name, path in repos:
        try:
            if board_config(path) is not None:
                continue
            if command_backlog_setup([str(path), "--apply"]) != 0:
                print(f"{name}: backlog-setup did not finish. Fix the cause, then run `olivercode backlog-setup {path} --apply`")
                continue
            config = board_config(path)
        except backlog_setup.SetupError as error:
            print(f"{name}: {error}")
            continue
        rel = backlog_setup.config_path(path).relative_to(path)
        claude = path / "CLAUDE.md"
        if claude.is_file() and "backlog-config.json" not in claude.read_text(encoding="utf-8", errors="ignore"):
            clean = subprocess.run(["git", "-C", str(path), "status", "--porcelain", "--", "CLAUDE.md"], capture_output=True, text=True).stdout.strip() == ""
            claude.write_text(claude.read_text(encoding="utf-8", errors="ignore") + f"\nBacklog config: `{rel}` names this repo's board.\n", encoding="utf-8")
            if clean:  # commit the line by explicit path so it does not sit as a stray change (#1035)
                subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "Name the backlog config in CLAUDE.md (#1035)", "--", "CLAUDE.md"], capture_output=True)
        if config is None:
            print(f"{name}: the board was not confirmed. Run `olivercode backlog-setup {path}` to see why")
        else:
            print(f"{name}: board https://github.com/users/{config['projectOwner']}/projects/{config.get('projectNumber', 0)}, config {rel}")
    return ""


def command_install(oc_root: Path) -> int:
    """Activate this checkout: symlink CLAUDE.md, the voice and every skill into ~/.claude.

    This is the step that makes the rules load in every session from any directory.
    Doing it by hand is four commands and fails silently in two ways -- `ln` into a
    missing ~/.claude/skills dies with a bare "No such file or directory", and
    replacing an existing real CLAUDE.md destroys rules the operator may not have
    copied anywhere yet.

    Never destructive: a real file or any other link at a target path, a dangling one or
    one into another OliverCode checkout included, is moved aside to `<name>.pre-olivercode`
    and the path is reported, because that file is usually the operator's entire
    accumulated ruleset and docs/SETUP.md Step 3 exists to merge it back in
    deliberately. Only a link an OliverCode install wrote that now dangles, because its
    checkout moved, is replaced in place. `uninstall` restores the backup. Install records
    the links it wrote in ~/.claude/.olivercode-install.json so uninstall need not guess.

    Every exit writes one `install` row to the run log with the exit code and, on a failure, a fixed word for the step: the one
    that raised or stopped install, else the first that failed while install went on (#1731).
    """
    at, failed = ["live-copy"], []  # the step in progress, and each step that failed while install went on
    code = None  # stays None when a step raises
    try:
        code = _install(oc_root, at, failed)
        return code
    finally:
        step = failed[0] if failed and code is not None else at[0]
        code = 1 if code is None else code
        agent_loop.append_run_log({"check": "install", "code": code, **({"step": step} if code else {}), "at": failure_log.stamp()})


def _install(oc_root: Path, at: list[str], failed: list[str]) -> int:
    """The steps of command_install. Each names itself in at[0] as it starts, and adds its word to `failed` when it fails and install goes on."""
    live = _live_copy.problem(oc_root)
    if live:
        print(f"  [FAIL] {live}")
        return 1
    from lib.cli import MIN_PYTHON, MIN_PYTHON_TEXT, PYTHON_FIX, gh_problem
    at[0] = "python"
    if sys.version_info[:2] < MIN_PYTHON:
        print(f"  [FAIL] Python is {sys.version_info[0]}.{sys.version_info[1]} and OliverCode needs {MIN_PYTHON_TEXT} or newer: {PYTHON_FIX}")
        return 1
    at[0] = "gh"
    old_gh = gh_problem()
    if old_gh:
        print(f"  [FAIL] {old_gh}")
        return 1
    at[0] = "inherit"
    claude_dir = _claude_dir()
    skills_dir = claude_dir / "skills"
    _inherit_local_config(oc_root, claude_dir)
    _inherit_memory(oc_root, claude_dir)
    first_install = _read_record(claude_dir) is None
    shipped = shipped_features(oc_root)
    features = new_features(claude_dir, shipped)  # read before this install writes the record
    print("OliverCode install — activating this checkout in ~/.claude")
    print("=" * 40)

    # A plain file sitting where a directory belongs is rare but real, and an unhandled
    # FileExistsError traceback is a poor first impression from the first command a fork
    # runs. Say what is wrong and what to do about it.
    at[0] = "claude-dir"
    for needed in (claude_dir, skills_dir):
        if needed.exists() and not needed.is_dir():
            print(f"  [FAIL] {needed} exists but is not a directory.")
            print("         Move or remove it, then re-run `olivercode install`.")
            return 1
    skills_dir.mkdir(parents=True, exist_ok=True)
    # The hooks are built here, since a fresh clone holds only their sources (HOOK-OUTPUTS-1)
    # and this checkout's .githooks links point at the built files.
    at[0] = "hook-build"
    _repo_gates.hook_templates(oc_root)
    at[0] = "links"
    backups: list[str] = []
    moved_links = _dangling_from_install(claude_dir, oc_root)

    def _link(target: Path, source: Path, keep_own: bool = False) -> str:
        """Point target at source. Returns a one-word status. With keep_own, a file or link the user put there stays as it is (#719)."""
        if keep_own and (target.exists() or target.is_symlink()) and not (target.is_symlink() and (_is_managed_rule(target) or target.resolve() == source.resolve())):
            return "kept"
        if target.is_symlink():
            if target.resolve() == source.resolve():
                return "already"
            # A link into this checkout or the override folder is install's own, so it moves in place.
            if str(target.relative_to(claude_dir)) in moved_links or _is_managed(target, oc_root):
                target.unlink()
                target.symlink_to(source)
                return "relinked"
        if target.exists() or target.is_symlink():
            # BACKUP-COLLISION-1: rename() overwrites an existing destination on POSIX, so the
            # backup name keeps counting until it is free and no earlier backup is ever replaced.
            backup = _unused(target.with_name(target.name + BACKUP_SUFFIX), ".")
            target.rename(backup)
            backups.append(str(backup))
            target.symlink_to(source)
            return "backed-up"
        target.symlink_to(source)
        return "linked"

    status = _link(claude_dir / "CLAUDE.md", oc_root / "CLAUDE.md")
    print(f"  [{status.upper()}] ~/.claude/CLAUDE.md")
    # CLAUDE.md imports the voice by this fixed path. A relative import from a symlinked
    # CLAUDE.md has no documented base directory, so it could silently load nothing.
    def _is_managed_rule(link: Path) -> bool:
        """True for a rules link install wrote: it points into this checkout or at the configured voice or design file."""
        target = link.resolve()
        return any(target == base or target.is_relative_to(base) for base in (oc_root.resolve(), voice_file(oc_root).resolve(), design_file(oc_root).resolve()))

    # DESIGN.md is read on visual work only, so CLAUDE.md does not import it.
    for name, source in (("VOICE.md", voice_file(oc_root)), ("DESIGN.md", design_file(oc_root))):
        print(f"  [{_link(claude_dir / name, source, keep_own=True).upper()}] ~/.claude/{name}")

    linked = already = 0
    wanted = wanted_skills(oc_root)
    for name, source in wanted.items():
        result = _link(skills_dir / name, source)
        if result == "already":
            already += 1
        else:
            linked += 1
    print(f"  [OK] skills: {linked} linked, {already} already correct")
    # A skill this checkout or the override folder removed leaves a dangling link that install wrote.
    retired = sorted(p.name for p in skills_dir.iterdir() if p.is_symlink() and not p.exists()
                     and (Path(os.readlink(p)) == oc_root / "skills" / p.name
                          or Path(os.readlink(p)).parent == override_dir()))
    for name in retired:
        (skills_dir / name).unlink()
    if retired:
        print(f"  [REMOVED] links to skills this checkout no longer has: {', '.join(retired)}")
    at[0] = "home"
    failure_log.home().mkdir(parents=True, exist_ok=True)  # the hooks log blocked commits only where this folder exists
    # The local file holds only the keys this version reads, each repo once, and repo paths that exist (#1295).
    for line in _converge_local_config():
        print(f"  {line}")
    print(f"  [INFO] {role_line()}")
    _remove_city_shortcut(claude_dir)
    expected = {k: oc_root / rel for k, rel in RULE_LINKS.items()}
    expected.update({f"skills/{name}": source for name, source in wanted.items()})
    written = {k: os.readlink(claude_dir / k) for k, src in expected.items()
               if (claude_dir / k).is_symlink() and (claude_dir / k).resolve() == src.resolve()}
    # no stamp yet, so an install that stops or fails below still reads as behind; the names stay, so what it brought is shown again
    _write_record(claude_dir, written, shipped=(_load_record(claude_dir) or {}).get("shipped"))

    at[0] = "launcher"
    try:
        for line in _queue_shim.install_launcher(oc_root, backups):
            print(line)
    except OSError as exc:
        print(f"  [FAIL] `olivercode` could not be put on the PATH ({exc}); run `olivercode install` again once it is fixed")
        failed.append("launcher")
    _remove_old_shim()

    # The Claude Code hooks are what hold the rules in every session, so install owns
    # them like the links above; claude_settings leaves the operator's own keys alone.
    at[0] = "settings"
    memory = _auto_memory_plan(oc_root, claude_dir)
    try:
        result = _claude_settings.install(claude_dir / "settings.json", auto_memory=memory)
        print(f"  [{result.upper()}] Claude Code hooks in ~/.claude/settings.json")
        if memory:
            _record_auto_memory()
        _set_auto_compact(claude_dir / "settings.json")
    except ValueError as exc:  # invalid JSON, or a shape the merge would have to guess at
        print(f"  [FAIL] ~/.claude/settings.json could not be merged ({exc}); left as it is, hooks not installed")
        failed.append("settings")
    else:
        at[0] = "automode"
        if _install_automode(claude_dir / "settings.json"):
            failed.append("automode")

    # A fresh clone has core.hooksPath unset, so git runs none of this checkout's own gates.
    # Set it only when unset and only in this checkout's own repo; a value the owner chose stays.
    at[0] = "git-hooks"
    own_repo = subprocess.run(["git", "-C", str(oc_root), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if _repo_gates.has_gates(oc_root) and own_repo.stdout.strip() and Path(own_repo.stdout.strip()).resolve() == oc_root.resolve():
        set_hooks = ["git", "-C", str(oc_root), "config", "core.hooksPath", ".githooks"]
        fix = shlex.join(set_hooks)
        problem = _repo_gates.gate_problem(oc_root)
        if not _repo_gates.hooks_path(oc_root):
            done = subprocess.run(set_hooks, capture_output=True).returncode == 0
            print("  [SET] core.hooksPath in the OliverCode checkout" if done
                  else f"  [WARN] could not set core.hooksPath; run `{fix}`")
        elif not problem:
            print("  [ALREADY] core.hooksPath in the OliverCode checkout")
        elif "not executable" in problem:
            print(f"  [WARN] {problem}; to fix it run `chmod +x {shlex.quote(str(oc_root / '.githooks' / 'pre-commit'))}`")
        else:
            print(f"  [WARN] {problem}; to fix it run `{fix}`")

    at[0] = "jobs"
    _schedule_jobs()
    _retire_removed_jobs(oc_root)
    close_fleet_sync_items()

    at[0] = "skill-links"
    broken = _broken_links(skills_dir)
    if broken:
        print(f"  [FAIL] broken symlinks in ~/.claude/skills/: {', '.join(broken)}")
        failed.append("skill-links")

    untouched = sorted(
        p.name for p in skills_dir.iterdir()
        if p.name and not p.name.startswith(".")
        and not (p.is_symlink() and p.exists() and (p.resolve().is_relative_to(oc_root) or _is_managed(p, oc_root)))
    )
    if untouched:
        print(f"  [KEPT] {len(untouched)} entr(y/ies) not managed by this checkout, left as-is: "
              f"{', '.join(untouched)}")
        print("         `olivercode discover --root <dir>` classifies them.")

    print()
    if backups:
        print("Backed up and kept — merge these in deliberately, since they are usually")
        print("the rules you already had (docs/SETUP.md Step 3):")
        for b in backups:
            print(f"  {b}")
        print()
    print(OWNER_STEPS)
    print()
    at[0] = "board"
    # Only a maintainer's install (an engineBranch set) gives the OliverCode checkout a board. A user's repos get theirs through the adoption skill.
    if not setting("engineBranch"):
        print('Each of your repos gets its board through "set up OliverCode" in Claude Code, or `olivercode backlog-setup DIR --apply` for each repo.')
    elif owner_terminal():
        board_step([("OliverCode", OC_ROOT)])
    else:
        print("Board step skipped here. Run `olivercode install` in your own terminal, or `olivercode backlog-setup DIR --apply` for each repo.")
    at[0] = "closing"
    print(closing_lines(oc_root))
    if features_text := new_features_text(features):
        print()
        print(features_text)
    if first_install:
        print()
        print(INTRODUCTION)
    if not failed:
        _write_record(claude_dir, written, setup_stamp(oc_root), {kind: sorted(lines) for kind, lines in shipped.items()})
    return 1 if failed else 0


def _trash_dir() -> Path:
    """The macOS Trash of the real home, resolved at call time so a test that sets HOME gets its own."""
    return Path.home() / ".Trash"


def _trash(path: Path) -> Path:
    """Move path into the Trash under its own name, numbered when that name is taken, and return where it landed."""
    trash = _trash_dir()
    trash.mkdir(exist_ok=True)
    dest = _unused(trash / path.name, " ")
    shutil.move(str(path), dest)
    return dest


def _unset_hooks(repos: list[tuple[str, Path]]) -> tuple[list[str], bool]:
    """Unset core.hooksPath in each repo where it still names OliverCode's `.githooks`, the value sync-hooks sets.
    Any other value is the owner's and stays. Returns the lines to print and whether a unset failed."""
    lines, failed = [], False
    for name, repo in repos:
        value = subprocess.run(["git", "-C", str(repo), "config", "--get", "core.hooksPath"], capture_output=True, text=True).stdout.strip()
        ours = {".githooks", "./.githooks", str(repo / ".githooks"), str((repo / ".githooks").resolve())}
        if not value:
            lines.append(f"  [ABSENT] {name}: core.hooksPath")
        elif value not in ours:
            lines.append(f"  [KEPT] {name}: core.hooksPath is {value}, which is not OliverCode's")
        elif subprocess.run(["git", "-C", str(repo), "config", "--unset", "core.hooksPath"], capture_output=True).returncode:
            lines.append(f"  [FAIL] {name}: core.hooksPath could not be unset; run git -C {repo} config --unset core.hooksPath")
            failed = True
        else:
            lines.append(f"  [OK] {name}: core.hooksPath unset")
    return lines, failed


def command_uninstall(oc_root: Path, run=subprocess.run) -> int:
    """Undo `install`: remove what it wrote in ~/.claude and nothing else, then move the OliverCode home to the Trash.

    A link is removed when it points into this checkout, or when it dangles and an
    OliverCode install wrote it (a checkout that moved), by the install record or, for an
    older install, by corroboration (see _dangling_from_install). Every other link stays,
    and so does a link into another live checkout. The install record goes too.
    The newest `<name>.pre-olivercode` backup install made is moved back once its path is
    free, and any older one is listed. The hook entries come out of settings.json by the
    same rule install uses to replace them, and every other key stays. Idempotent.

    `core.hooksPath` is unset in this checkout, each private repo and each adopted repo where it names `.githooks`,
    the value sync-hooks set; a value the owner set elsewhere stays. The home folder (run log,
    owner queue, decision ledger) goes last, to the Trash, so it can still be restored.
    """
    claude_dir = _claude_dir()
    skills_dir = claude_dir / "skills"
    root = oc_root.resolve()
    moved_links = _dangling_from_install(claude_dir, oc_root) if claude_dir.is_dir() else set()
    print("OliverCode uninstall — removing what install wrote in ~/.claude")
    print("=" * 40)

    def _points_into(link: Path, base: Path) -> bool:
        # resolve() follows a link whose target is gone as far as it can, so a skill
        # deleted from the checkout after install still reads as this checkout's.
        target = link.resolve()
        return target == base or target.is_relative_to(base)

    def _restore(path: Path) -> bool:
        backups = _backups(path)
        if backups and not (path.exists() or path.is_symlink()):
            backups[-1].rename(path)  # the newest is what sat here right before the last install
            return True
        return False

    for name, rel in RULE_LINKS.items():
        path, note = claude_dir / name, ""
        if path.is_symlink() and (_points_into(path, (root / rel).resolve()) or _points_into(path, voice_file(root).resolve()) or name in moved_links):
            if not path.exists():
                note = f" (it pointed at {os.readlink(path)}, which is gone)"
            path.unlink()
            status = "restored" if _restore(path) else "removed"
        elif _restore(path):
            status = "restored"
        elif path.exists() or path.is_symlink():
            status, note = "kept", " (it is not a link install wrote)"
        else:
            status = "absent"
        print(f"  [{status.upper()}] ~/.claude/{name}{note}")

    removed = dangling = restored = 0
    if skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir()):
            if not entry.is_symlink():
                continue
            ours = _points_into(entry, root / "skills") or _points_into(entry, override_dir().resolve())
            moved = not ours and f"skills/{entry.name}" in moved_links
            if ours or moved:
                entry.unlink()
                removed += 1
                dangling += moved
        bases = {b.name.split(BACKUP_SUFFIX)[0] for b in skills_dir.iterdir() if BACKUP_SUFFIX in b.name}
        restored = sum(_restore(skills_dir / base) for base in sorted(bases))
    moved_note = f" ({dangling} of them dangling from a checkout that moved)" if dangling else ""
    print(f"  [OK] skills: {removed} link(s) removed{moved_note}, {restored} backup(s) restored")

    broken_settings = False
    _remove_auto_compact(claude_dir / "settings.json")  # first, so a file left with nothing but hooks is still deleted
    try:
        result = _claude_settings.remove(claude_dir / "settings.json", oc_root, auto_memory=_auto_memory_added())
        print(f"  [{result.upper()}] Claude Code hooks in ~/.claude/settings.json")
    except ValueError as exc:
        print(f"  [FAIL] ~/.claude/settings.json could not be read ({exc}); left as it is, hooks not removed")
        broken_settings = True

    _remove_city_shortcut(claude_dir)

    jobs = remove_jobs(oc_root, run=run)
    if not jobs:
        print("  [ABSENT] launchd jobs")

    for line in _queue_shim.uninstall_launcher(oc_root):
        print(line)

    named = [("OliverCode", oc_root), *private_repos().items()]
    seen = {repo.resolve() for _, repo in named}
    added = [(repo.name, repo) for repo in repo_repair.adopted(placement.config()) if repo.resolve() not in seen]
    hook_lines, broken_hooks = _unset_hooks(named + added)
    for line in hook_lines:
        print(line)

    leftovers = [b for name in RULE_LINKS for b in _backups(claude_dir / name)]
    leftovers += _backups(_queue_shim.launcher_path())
    if skills_dir.is_dir():
        leftovers += sorted(b for b in skills_dir.iterdir() if BACKUP_SUFFIX in b.name)
    (claude_dir / INSTALL_RECORD).unlink(missing_ok=True)
    print()
    if leftovers:
        print("Older backups left in place. An earlier install made each one, or something")
        print("now sits at its original path:")
        for b in leftovers:
            print(f"  {b}")
        print()
    if (claude_dir / f"skills{BACKUP_SUFFIX}").exists():
        print(f"~/.claude/skills{BACKUP_SUFFIX} is your own copy from docs/SETUP.md Step 2; uninstall leaves it.")
        print()
    print(f"Uninstall finished: {len(jobs)} scheduled job(s) removed.")
    home = failure_log.home_path()
    broken_home = False
    if home.is_symlink() or home.exists():
        try:
            trashed = _trash(home)
            print(f"OliverCode home moved to the Trash: {trashed}")
        except OSError as exc:
            print(f"  [FAIL] {home} could not be moved to the Trash ({exc}); left as it is")
            broken_home = True
    else:
        print(f"  [ABSENT] OliverCode home {home}")
    return 1 if broken_settings or broken_hooks or broken_home else 0
