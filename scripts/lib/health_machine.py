"""Machine checks: the scheduled jobs, sleep settings, long Claude processes and memory pressure of this computer.

Drain and maintain also read the process and memory functions here."""

from __future__ import annotations

import ctypes
import getpass
import os
import re
import subprocess
import sys
from pathlib import Path

from lib import launchd, process_table
from lib.cli import MIN_PYTHON, MIN_PYTHON_TEXT, python_version
from lib.health_report import row
from lib.repo_state import Problem
from lib.health_standards import install_linked
from lib.local_config import OC_ROOT


def job_lines() -> tuple[list[str], list[str]]:
    """(missing, removed): one line per job install schedules that launchd has not loaded, with what stops without it and the command
    that loads it (#1597), and one per job the user removed with its unschedule command, with the command that turns it back on. A
    removed job is not a failure, so health prints that line and nothing else for it (#1609). Nothing is checked off macOS, for a
    relocated HOME or where install has not linked this checkout, since install loads no job there."""
    from lib.cmd_install import install_jobs, real_home
    missing, removed = [], []
    if not (real_home() and install_linked(OC_ROOT)):
        return missing, removed
    for job in install_jobs():
        if launchd.is_removed(job.module.LABEL):
            removed.append(f"The {job.name} is off, because you removed it. `olivercode {job.command} --schedule` turns it back on")
        elif not launchd.loaded(job.module.LABEL):
            missing.append(f"The {job.name} is not loaded, so {job.stops}. Load it with `olivercode {job.command} --schedule`")
    return missing, removed


def old_job_python(plist_file: Path) -> str:
    """The line when the job in `plist_file` runs a python3 below the minimum, else "". Shared by `olivercode health` and
    `olivercode maintain`."""
    args = launchd.job_arguments(plist_file)
    if not args or not isinstance(args[0], str):
        return ""
    found = python_version(args[0])
    if found is not None and found >= MIN_PYTHON:
        return ""
    shown = ".".join(map(str, found)) if found else "unknown version"
    return (f"{plist_file.stem} runs {args[0]} ({shown}), below {MIN_PYTHON_TEXT}: run `olivercode maintain --schedule` "
            f"to reinstall it with {launchd.job_python()}")


def _check_scheduled_jobs(agents: Path | None = None) -> list[Problem]:
    """Fail for each job install schedules that is not loaded (#1597), and when an OliverCode launchd job runs a python or an
    olivercode script that is gone: launchd keeps the job and it fails on every run, so a worktree removed after its install turns
    the job off with no error (#1399). Only the first two arguments are checked: they are the python and the script, and a later
    argument may be a path that never had to exist."""
    folder = agents or launchd.agents_dir()
    jobs = sorted(folder.glob("com.olivercode.*.plist"))
    missing, removed = job_lines()
    if not jobs and not missing and not removed:
        return []
    gone = [(plist_file.stem, a) for plist_file in jobs for a in launchd.job_arguments(plist_file)[:2]
            if isinstance(a, str) and not Path(a).exists()]
    rows = [row("INFO", line) for line in removed]
    old = [text for plist_file in jobs if plist_file.stem not in {label for label, _ in gone} and (text := old_job_python(plist_file))]
    if not gone and not missing and not old:
        return rows + [row("OK", "every OliverCode scheduled job runs a file that exists")]
    lines = missing + old + [f"{label} runs {path}, which does not exist. Reschedule the job from a checkout that exists, or remove it "
                       "with its unschedule command" for label, path in gone]
    return rows + [row("FAIL", line) for line in lines]


SLEEP_FIX = ("In System Settings, open Battery or Energy and turn off sleep on power adapter, "
             "or run `caffeinate -dimsu` in a terminal before leaving")


def sleep_warning(pmset_text: str) -> str | None:
    """The one plain line naming the fix when `pmset -g` shows a sleep that would stop a session, else None.

    Only system sleep counts, when its timer is above 0 minutes: a dark display stops no process. A system sleep that
    powerd reports as prevented by caffeinate holds the machine awake, so it does not count.
    """
    for line in pmset_text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "sleep" and parts[1].isdigit() and int(parts[1]) > 0 and "caffeinate" not in line:
            return f"This Mac would stop work on system sleep. {SLEEP_FIX}"
    return None


def _pmset_text() -> str:
    return subprocess.run(["pmset", "-g"], capture_output=True, text=True, timeout=15).stdout


def _check_sleep(runner=None, system: str | None = None) -> list[Problem]:
    """Warn, never fail, when a sleep setting would stop a session. Skips on a host that is not macOS.

    `runner` stands in for `pmset -g` in tests, so no check here reads the live machine.
    """
    if (system or sys.platform) != "darwin":
        return [row("INFO", "not macOS, so sleep settings were not checked")]
    try:
        text = (runner or _pmset_text)()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return [row("WARN", "pmset did not answer, so sleep settings were not checked")]
    warning = sleep_warning(text)
    return [row("WARN", warning) if warning else row("OK", "no sleep setting would stop work")]


CLAUDE_PS_FIELDS = "pid=,etime=,user=,rss=,comm="


def old_processes(ps_text: str, user: str) -> list[tuple[str, str, int, str]]:
    """(pid, running time, resident KB, command name) for each process of `user` running a day or
    more, from `ps -axo pid=,etime=,user=,rss=,comm=` text. Another account's is not this user's."""
    out = []
    for line in ps_text.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5 or "-" not in parts[1] or parts[2] != user or not parts[3].isdigit():
            continue
        out.append((parts[0], parts[1], int(parts[3]), Path(parts[4]).name))
    return out


def long_claude_processes(ps_text: str, user: str | None = None) -> list[tuple[str, str, int]]:
    """(pid, running time, resident KB) for each claude process this user ran a day or more."""
    found = old_processes(ps_text, user or getpass.getuser())
    return [(pid, etime, rss) for pid, etime, rss, comm in found if comm == "claude"]


def _memory(kb: int) -> str:
    mb = kb / 1024
    return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb:.0f} MB"


def _ps_text() -> str:
    return process_table._ps("-axo", CLAUDE_PS_FIELDS)


# `top` prints a process's footprint, which counts the compressed and swapped pages that a resident size leaves out (#1637).
TOP_ROW = re.compile(r"^(\d+)\*?[ \t]+(\d+(?:\.\d+)?)([BKMGT])[+-]?[ \t]*$", re.M)
UNIT_KB = {"B": 1 / 1024, "K": 1, "M": 1024, "G": 1024 ** 2, "T": 1024 ** 3}


def _top_text() -> str:
    return subprocess.run(["top", "-l", "1", "-stats", "pid,mem"], capture_output=True, text=True, timeout=30, check=True).stdout


def footprints(runner=None) -> dict[int, int] | None:
    """pid -> footprint in KB for every account's processes, from one `top` sample, or None when it cannot be read."""
    try:
        text = (runner or _top_text)()
    except (OSError, subprocess.SubprocessError):
        return None
    return {int(pid): int(float(n) * UNIT_KB[unit]) for pid, n, unit in TOP_ROW.findall(text)} or None


def _check_long_claude(runner=None, user: str | None = None, top=None) -> list[Problem]:
    """Warn, never fail, with one line for the Claude processes of this user that have run for a day or more: their count, their
    memory and each process id with its running time and memory. Memory is the footprint, or the resident size when that read
    fails, and the line says which (#1637). Ends no process and changes no thread (#1618).

    `runner` stands in for `ps` and `top` for `top` in tests, so no check here reads the live machine.
    """
    try:
        text = (runner or _ps_text)()
    except (OSError, subprocess.SubprocessError):
        return [row("WARN", "the process list did not answer, so Claude processes were not checked")]
    found = long_claude_processes(text, user)
    if not found:
        return [row("OK", "no Claude process of yours has run for a day")]
    sizes = footprints(top)
    if sizes is not None and all(int(pid) in sizes for pid, _, _ in found):
        found = [(pid, etime, sizes[int(pid)]) for pid, etime, _ in found]
        measure = "Figures are footprints, with compressed and swapped memory included"
    else:
        measure = "Figures are resident sizes, which leave out compressed and swapped memory, because the footprint read failed"
    total = sum(kb for _, _, kb in found)
    rows = "\n    ".join(f"process {pid} has run {etime}, using {_memory(kb)}" for pid, etime, kb in found)
    return [row("WARN", f"{len(found)} Claude process(es) of yours have run for a day or more, using {_memory(total)} in total. {measure}. "
                        f"Archive finished threads in the app to close them; OliverCode ends none of them.\n    {rows}")]


PRESSURE = {1: "normal", 2: "warning", 4: "critical"}  # kern.memorystatus_vm_pressure_level
LOW = 2
PROCESS_LIMIT_KB = 4 * 1024 ** 2  # shortcut: a large program on a large computer can pass it, raise it when one warns for no reason
LARGEST = 5
SERVICE_FOLDERS = ("/System/Library/", "/usr/libexec/", "/usr/sbin/", "/sbin/")
RESTART = "restart the computer, which also ends a heads down run"
RESTART_REQUIRED = "A restart of the computer is required"  # starts the one warning of memory_report that a restart cannot be avoided (#2157)
SWAP_FULL = 0.9  # a restart is required once swap is used past this share


def _sysctl_text() -> str:
    # By full path: the daily job's PATH (launchd.job_path) has no /usr/sbin, and plists already installed keep it.
    return subprocess.run(["/usr/sbin/sysctl", "kern.memorystatus_vm_pressure_level", "vm.swapusage", "hw.memsize"],
                          capture_output=True, text=True, timeout=15, check=True).stdout


def _read_memory(runner=None) -> tuple[int | None, str, int, float]:
    """(pressure level, swap in use, the computer's memory in KB, the share of swap used). What cannot be read is None, "", 0 or 0.0."""
    try:
        text = (runner or _sysctl_text)()
    except (OSError, subprocess.SubprocessError):
        return None, "", 0, 0.0
    level = re.search(r"^kern\.memorystatus_vm_pressure_level:\s*(\d+)", text, re.M)
    swap = re.search(r"^vm\.swapusage:.*?total = (\d+(?:\.\d+)?)([KMGT]).*?used = (\d+(?:\.\d+)?)([KMGT])", text, re.M)
    size = re.search(r"^hw\.memsize:\s*(\d+)", text, re.M)
    used = float(swap[3]) * UNIT_KB[swap[4]] if swap else 0
    whole = float(swap[1]) * UNIT_KB[swap[2]] if swap else 0
    return (int(level[1]) if level else None, _memory(int(used)) if swap else "", int(size[1]) // 1024 if size else 0,
            used / whole if whole else 0.0)


def memory_pressure() -> tuple[int | None, str, int]:
    """(pressure level, swap in use, the computer's memory in KB). What cannot be read is None, "" or 0."""
    return _read_memory()[:3]


def restart_text(warnings: list[str]) -> str:
    """The warning that says a restart is required, or "" when `warnings` has none."""
    return next((w for w in warnings if w.startswith(RESTART_REQUIRED)), "")


def pressure_text(level: int | None, swap: str) -> str:
    name = "unreadable" if level is None else PRESSURE.get(level, f"level {level}")
    return f"memory pressure {name} with swap in use {swap or 'unreadable'}"


def _names_text() -> str:
    return process_table._ps("-axww", "-o", "pid=,rss=,comm=")


def _program_name(comm: str) -> str:
    """The base name of `comm`, which is a program's path or the title it gave itself. A title can hold a command line, so
    only its first word is kept."""
    whole = comm.startswith("/") and (" " not in comm or os.path.exists(comm))
    return Path(comm if whole else comm.split()[0]).name.rstrip(":")


def _pid_path(pid: int) -> str:
    """The path of a process's program, for one `ps` names without a path. "" when macOS does not say."""
    buf = ctypes.create_string_buffer(4096)
    try:
        length = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buf, len(buf))
    except (OSError, AttributeError):
        return ""
    return buf.value.decode(errors="replace") if length > 0 else ""


def _work_in_progress() -> tuple[dict[int, str], set[int]] | None:
    """(the work each process is part of, every process listed), or None when
    the list cannot be read. A process is part of work when process_table's work
    rule matches it, when it runs under a match or when it started one. No land
    lock is tested."""
    try:
        rows, run = process_table.table(), process_table.commands()
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not rows or not run:
        return None
    marked: dict[int, str] = {}
    for pid, (parent, _, program) in rows.items():
        why = process_table.work(program, run.get(pid, ""))
        if not why or why == "a Claude session":  # every chat is one: a chat is in use only through what it runs or what runs it
            continue
        part, starters = process_table.tree({pid}, rows), set()
        while parent > 1 and parent in rows and parent not in starters:  # process 1 starts everything
            starters.add(parent)
            parent = rows[parent][0]
        for member in part | starters:
            marked.setdefault(member, why)
    return marked, set(rows)


def _in_use(pid: int, work) -> str:
    """"" when closing the process ends no work that is known, else its mark."""
    if work is None or (pid and pid not in work[1]):  # process 0, the kernel, is in no `ps` list
        return "unknown whether in use"
    return f"in use by {work[0][pid]}" if pid in work[0] else ""


def memory_report(system: str | None = None, sysctl=None, top=None, ps=None) -> tuple[list[str], list[str]]:
    """(each warning of low memory or of one process over the limit, each note on what could not be read). A warning's first line
    names its processes, and low memory lists suggested actions under it. It reads only, ends no process and prints no command
    line. Empty off macOS. `sysctl`, `top` and `ps` stand in for those commands in tests (#1637)."""
    if (system or sys.platform) != "darwin":
        return [], []
    level, swap, total, used = _read_memory(sysctl)
    sizes = footprints(top)
    try:
        listed = [line.split(None, 2) for line in (ps or _names_text)().splitlines()]
    except (OSError, subprocess.SubprocessError):
        listed = []
    listed = {int(r[0]): (int(r[1]), r[2].strip()) for r in listed if len(r) == 3 and r[0].isdigit() and r[1].isdigit()}
    resident = sizes is None
    if resident:
        sizes = {pid: kb for pid, (kb, _) in listed.items()}
    ranked = sorted(sizes.items(), key=lambda item: (-item[1], item[0]))
    half = 0 < total // 2 < PROCESS_LIMIT_KB
    limit = total // 2 if half else PROCESS_LIMIT_KB
    over = [(pid, kb) for pid, kb in ranked if kb > limit]
    low = level is not None and level >= LOW

    def label(pid: int) -> str:
        comm = listed.get(pid, (0, "" if pid else "kernel_task"))[1]
        return f"{_program_name(comm)} (process {pid})" if comm else f"process {pid}"

    def service(pid: int) -> bool:
        comm = listed.get(pid, (0, ""))[1]
        return not pid or (comm if comm.startswith("/") else _pid_path(pid)).startswith(SERVICE_FOLDERS)

    bound = f"half of the computer's {_memory(total)}" if half else _memory(PROCESS_LIMIT_KB)
    work = _work_in_progress() if low or over else None
    if not listed:
        work = None
    unknown = ". Whether work is in progress is unknown, so wait until any running work ends before restarting"
    wait = ". Wait until that work ends before restarting" if work and work[0] else "" if work else unknown
    measure = "resident size, because the footprint read failed" if resident else "footprint"

    def restart(mark: str) -> str:
        return f"{RESTART}. How much memory a restart returns is unknown{wait or (unknown if mark else '')}"

    warnings = []
    if low:
        top_rows = ranked[:LARGEST]
        named = ", ".join(f"{label(pid)} {_memory(kb)}" for pid, kb in top_rows) or "the processes could not be read"
        lines = [f"memory is low: {pressure_text(level, swap)}. Largest by {measure}: {named}"]
        if top_rows:
            lines.append("Suggested actions, largest first. OliverCode performs none of them:")
        for pid, kb in top_rows:
            mark = _in_use(pid, work)
            if service(pid):
                action = f"{mark}; {restart(mark)}" if mark else restart(mark)
            else:
                action = f"{mark}, leave it running" if mark else "quit and reopen it"
            lines.append(f"- {label(pid)} holds up to {_memory(kb)}: {action}")
        warnings.append("\n    ".join(lines))
    for pid, kb in over:
        mark = _in_use(pid, work)
        if service(pid):
            fix = f"Fix: {RESTART}, since it is a system service{wait or (unknown if mark else '')}"
        elif mark:
            fix = f"It is {mark}, so leave it running until its work ends"
        else:
            fix = "Fix: quit and reopen it"
        warnings.append(f"{label(pid)} holds {_memory(kb)} by {measure}, more than {bound}. {fix}. OliverCode ends no process")
    if low and used > SWAP_FULL and (big := next(((pid, kb) for pid, kb in over if service(pid)), None)):
        warnings.insert(0, f"{RESTART_REQUIRED}: {label(big[0])}, a system service, holds {_memory(big[1])} by {measure}, more than {bound}, and swap in use "
                           f"is {swap}, {used:.0%} of it. Stop any run first, since a restart ends it. OliverCode ends no process")
    notes = []
    if level is None:
        notes.append("memory pressure could not be read")
    if not ranked:
        notes.append("the processes could not be read, so none was checked against the limit")
    elif resident and not warnings:
        notes.append("the footprint read failed, so processes were checked by resident size, which leaves out compressed and swapped memory")
    return warnings, notes


def _check_pressure(system: str | None = None, sysctl=None, top=None, ps=None) -> list[Problem]:
    """Warn, never fail, when macOS reports memory pressure or one process holds too much (`memory_report`, #1637)."""
    if (system or sys.platform) != "darwin":
        return [row("INFO", "not macOS, so memory pressure was not checked")]
    warnings, notes = memory_report(system, sysctl, top, ps)
    return [row("WARN", text) for text in warnings + notes] or [row("OK", "memory pressure is normal and no process holds too much")]
