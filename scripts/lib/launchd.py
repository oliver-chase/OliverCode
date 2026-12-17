"""One per-user launchd job: the bootout, plist and bootstrap steps every scheduled command shares."""

from __future__ import annotations

import os
import plistlib
import pwd
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from lib import failure_log
from lib.cli import MIN_PYTHON, newer_python
from lib.local_config import OC_ROOT


RULE_LINKS = {"CLAUDE.md": Path("CLAUDE.md"), "VOICE.md": Path("docs") / "VOICE.md", "DESIGN.md": Path("docs") / "DESIGN.md"}
AGENT_LINKS = {"agents/audit-reader.md": Path("core") / "agents" / "audit-reader.md",
               "agents/product-owner.md": Path("core") / "agents" / "product-owner.md",
               "agents/architect.md": Path("core") / "agents" / "architect.md",
               "agents/strategist.md": Path("core") / "agents" / "strategist.md"}
REMOVED_JOBS = tuple("com.olivercode." + name for name in ("city", "workmap", "idle-sessions", "review", "gap-sweep", "burndown", "sweep", "lessons", "fleet-sync", "issues-page", "board-sweep", "version-cut"))


def supported() -> bool:
    """launchd exists only on macOS."""
    return sys.platform == "darwin"


def agents_dir(home: Path | None = None) -> Path:
    """The folder holding a user's launchd plists."""
    return (home or Path.home()) / "Library" / "LaunchAgents"


def loaded(label: str) -> bool:
    """True when launchd holds the job LABEL for this user."""
    return subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, timeout=5).returncode == 0


def unload(label: str) -> None:
    """Take the job LABEL out of launchd and leave its plist, so `load` can bring it back."""
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)


def load(label: str) -> bool:
    """Load the job LABEL from its plist again. False when launchd refuses it or the plist is gone."""
    path = agents_dir() / f"{label}.plist"
    return path.is_file() and subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], capture_output=True).returncode == 0


def removed_path(label: str) -> Path:
    """The marker the unschedule command leaves for LABEL, in the OliverCode home (OLIVERCODE_HOME overrides it)."""
    return failure_log.home_path() / "unscheduled" / label


def is_removed(label: str) -> bool:
    """True when the user ran LABEL's unschedule command and has not run its schedule command since, so install and health leave it off (#1609)."""
    return removed_path(label).exists()


def job_arguments(plist_file: Path) -> list:
    """The ProgramArguments of the job file PLIST_FILE, or [] when the file is missing, corrupt or has none."""
    try:
        args = plistlib.loads(plist_file.read_bytes()).get("ProgramArguments")
    except (OSError, ValueError, AttributeError):
        return []
    return args or []


def cron_line(plist: dict) -> str:
    """The crontab line that does what the plist's job does, from its interval or calendar timing."""
    if "StartInterval" in plist:
        minutes = plist["StartInterval"] // 60
        when = f"*/{minutes} * * * *"
    else:
        cal = plist.get("StartCalendarInterval", {})
        when = f"{cal.get('Minute', 0)} {cal.get('Hour', 0)} * * *"
    command = " ".join(shlex.quote(a) for a in plist["ProgramArguments"])
    log = shlex.quote(plist.get("StandardOutPath", "/dev/null"))
    return f"{when} {command} >> {log} 2>&1"


def job_path() -> str:
    """The PATH every job runs with: the folder holding gh first, then the usual install folders and the launchd default."""
    found = shutil.which("gh")
    folders = ([str(Path(found).parent)] if found else []) + ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    return os.pathsep.join(dict.fromkeys(folders))


def job_python() -> str:
    """The python3 every scheduled job runs: one that meets the minimum, else the system python3 so the job still installs."""
    if sys.version_info[:2] >= MIN_PYTHON:
        return sys.executable
    return newer_python() or shutil.which("python3") or "/usr/bin/python3"


def job(label: str, args: list[str], log: str, **timing) -> dict:
    """The plist of a job that runs `olivercode ARGS` and writes its output to LOG in the failure-log folder."""
    out = str(failure_log.home() / log)
    return {"Label": label, "ProgramArguments": [job_python(), str(OC_ROOT / "scripts" / "olivercode"), *args],
            "StandardOutPath": out, "StandardErrorPath": out, **timing}


def schedule(on: bool, label: str, build, removed: str, installed: str) -> int:
    """Replace the job LABEL with the plist BUILD returns, or remove it when ON is false. Removing it leaves a marker that install and
    health read, and turning it on clears the marker (#1609)."""
    domain, path = f"gui/{os.getuid()}", agents_dir() / f"{label}.plist"
    if not supported():  # off macOS nothing is installed: print the crontab line to add, or the one to remove
        if not on:
            print(f"Scheduling uses launchd, which only macOS has, so nothing is installed here. Delete the {removed} line ({label}) from `crontab -e` if you added one.")
            return 1
        print(f"Scheduling uses launchd, which only macOS has, so the {removed} is not installed. Add this line with `crontab -e`:")
        print(cron_line(build()))
        return 1
    marker = removed_path(label)
    if on:
        marker.unlink(missing_ok=True)
    unload(label)
    if not on:
        path.unlink(missing_ok=True)
        failure_log.home()  # creates the home folder private, before the marker goes in
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        print(f"Removed the {removed} ({label}).")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    plist = build()
    plist.setdefault("EnvironmentVariables", {}).setdefault("PATH", job_path())
    path.write_bytes(plistlib.dumps(plist))
    ran = subprocess.run(["launchctl", "bootstrap", domain, str(path)], capture_output=True, text=True)
    if ran.returncode:
        print(f"Wrote {path} but launchctl refused it: {ran.stderr.strip()}")
        return 1
    print(f"Installed {label}: {installed}")
    return 0


GH_REPLAY_LABEL = "com.olivercode.gh-replay"
MAINTAIN_LABEL = "com.olivercode.maintain"


def real_home() -> bool:
    """True on a Mac when HOME is the real home folder, so a test or a relocated HOME never loads or removes a job."""
    return sys.platform == "darwin" and Path.home().resolve() == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


class Job(NamedTuple):
    """A job install schedules, with the words install, health and the session start check say about it."""
    name: str
    label: str  # the launchd label of the job
    command: str  # `olivercode <command> --schedule` loads it
    when: str
    changes: str
    stops: str  # what stops working without it
    summary: str  # one line, which `olivercode guide` prints


def install_jobs() -> tuple[Job, ...]:
    """The jobs install schedules."""
    return (
        Job("GitHub replay job", GH_REPLAY_LABEL, "gh-limit", "every 10 minutes",
            "Sends the GitHub writes queued during a rate limit, such as issues, comments and board cards, and deletes each from the queue "
            "once sent. One that keeps failing moves to your owner queue, and the report is saved in ~/.olivercode/gh-queue-report.txt",
            "GitHub writes queued during a rate limit are never sent",
            "Sends the GitHub writes queued during a rate limit"),
        Job("daily maintenance job", MAINTAIN_LABEL, "maintain", "daily at 06:30",
            "Deletes merged local branches, merged and clean worktrees, records of worktrees whose folder is gone, identical numbered sync "
            "copies, the jobs of removed commands, and stale locks, unread files, old log lines and 14 day old land logs in ~/.olivercode. "
            "The full list is in docs/REFERENCE.md. Turn the job off with `olivercode maintain --unschedule`",
            "branches, worktrees and logs pile up, a clean OliverCode checkout stops updating itself and, with dailyRepoChanges on, adopted "
            "repos stop being repaired",
            "Checks this machine and repairs what is safe"),
    )
