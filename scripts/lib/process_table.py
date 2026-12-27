"""Reads what a process is doing, from the process table: `table`, `commands` and `tree` list the live processes and what runs under a process.
`work` says which process does real work, for the health and storage reports."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

INLINE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")  # a shell's or Python's command given as text
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
VALIDATORS = {"validate.sh", "run-tests.sh", "validate_gates.py", "smoke_runner.py"}
RUNNERS = {
    "unittest", "pytest", "py.test", "jest", "jest.js", "vitest", "vitest.mjs",
    "mocha", "playwright", "rspec", "phpunit", "ctest", "tox", "xcodebuild"
}
PACKAGE_TOOLS = {"npm", "npm-cli.js", "pnpm", "pnpm.cjs", "yarn", "yarn.js"}
CHECK_NAMES = re.compile(r"(test|validate|check)(:.*)?")


def _ps(*args: str) -> str:
    return subprocess.run(
        ["ps", *args], capture_output=True, text=True, errors="replace",
        timeout=20, check=True
    ).stdout


def listing(*args: str) -> str:
    """What `ps` prints for ARGS even when it exits nonzero, or "" where it cannot run."""
    try:
        return _ps(*args)
    except subprocess.CalledProcessError as failed:
        return failed.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def table() -> dict[int, tuple[int, int, str]]:
    """pid -> (parent, process group, program) for each live process."""
    ps_out = _ps("-A", "-ww", "-o", "pid=,ppid=,pgid=,state=,comm=")
    rows = (line.split(None, 4) for line in ps_out.splitlines())
    return {
        int(r[0]): (int(r[1]), int(r[2]), r[4].strip()) for r in rows
        if len(r) == 5 and not r[3].startswith("Z")
    }


def commands() -> dict[int, str]:
    rows = (line.split(None, 1) for line in _ps("-A", "-ww", "-o", "pid=,command=").splitlines())
    return {int(r[0]): r[1] for r in rows if len(r) == 2 and r[0].isdigit()}


def tree(roots: set[int], rows: dict) -> set[int]:
    """`roots`, everything under them and the members of each process group one of those leads."""
    pids, size = set(roots), -1
    while size != len(pids):
        size = len(pids)
        pids |= {pid for pid, (parent, group, _) in rows.items() if parent in pids or group in pids}
    return pids - {os.getpid()}


def work(program: str, command: str) -> str:
    """What real work a process is, '' for none, judged by the program it runs.
    The text of an inline shell or Python command is never read, so a loop that waits for a validation is not one."""
    if "/" in program and f"{command} ".startswith(f"{program} "):
        first, words = program, command[len(program):].split()
    else:
        first, *words = command.split() or [""]
    name = Path(first).name.lstrip("-").lower()
    interpreter = name in SHELLS or name.startswith("python") or name == "node"
    if interpreter:
        flags = words[: next(
            (i for i, w in enumerate(words) if not w.startswith("-")), len(words)
        )]
        if name != "node" and any(INLINE.fullmatch(f) for f in flags):
            return ""
        if name == "node" and "--test" in flags:
            return "a test runner"
    else:
        words = [first, *words]
    for i, word in enumerate(words if interpreter else words[:1]):
        base, after = Path(word).name, words[i + 1:i + 3]
        if base == "claude":
            return "a Claude session"
        if base == "olivercode" and after[:1] and \
                after[0] in ("land", "drain", "dispatch", "promote"):
            return f"olivercode {after[0]}"
        if base in VALIDATORS:
            return f"the validation script {base}"
        if base in RUNNERS or re.fullmatch(r"test_.+\.py|.+_test\.py", base):
            return f"the test runner {base}"
        script = after[1:] if after[:1] == ["run"] else after
        if base in PACKAGE_TOOLS and script and \
                CHECK_NAMES.fullmatch(script[0]):
            return f"{base} {script[0]}"
        if base in ("go", "cargo", "swift", "make") and after[:1] and \
                CHECK_NAMES.fullmatch(after[0]):
            return f"{base} {after[0]}"
    return ""


STATUS_SECONDS = 300  # an `olivercode where` request this old is stuck: the answer is read from files and takes seconds


def _elapsed(etime: str) -> int:
    """Seconds in a `ps` etime, `[[dd-]hh:]mm:ss`."""
    days, _, clock = etime.rpartition("-")
    parts = [int(p) for p in clock.split(":")]
    secs = 0
    for part in parts:
        secs = secs * 60 + part
    return secs + int(days or 0) * 86400


def old_status_requests(listing_text: str | None = None, user: str | None = None) -> list[int]:
    """The pids of this user's `olivercode where` requests that have run over STATUS_SECONDS, and no other program.
    `listing_text` stands in for `ps -o pid=,etime=,user=,command=` in tests."""
    text = listing("-A", "-ww", "-o", "pid=,etime=,user=,command=") if listing_text is None else listing_text
    user = user or os.environ.get("USER", "")
    found = []
    for line in text.splitlines():
        row = line.split(None, 3)
        if len(row) < 4 or not row[0].isdigit() or row[2] != user or int(row[0]) == os.getpid():
            continue
        words = row[3].split()
        try:
            late = _elapsed(row[1]) > STATUS_SECONDS
        except ValueError:
            continue
        if late and any(Path(w).name == "olivercode" and words[i + 1:i + 2] == ["where"] for i, w in enumerate(words)):
            found.append(int(row[0]))
    return found
