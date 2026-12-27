"""The size ceiling (#879, #882): `olivercode limits check` prints the tracked line count against the ceiling in docs/LIMITS.json, exits 0 whatever the count, and 1 on bad usage or outside a git repository.
The ceiling is one number, the measured size the owner last accepted; it warns, never blocks, changes only by hand so two landings never conflict on it, and leaves test files, the ceiling file and the generated changelog free."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from lib import failure_log, gitfiles, local_config, repo_state, saved_state
from lib.local_config import setting

LIMITS_FILE = "docs/LIMITS.json"
TEST_FILE = re.compile(r"(^|/)([Tt]ests?|spec|__tests__)/|(^|/)test_[^/]*$|[._](test|spec)\.\w+$|\w(Tests?|Spec|IT)\.(java|kt|cs|php|swift)$")  # the landing check reads it too
USAGE = "Usage: olivercode limits check [--root DIR]"
KINDS = (
    ("tests", TEST_FILE),
    ("docs", re.compile(r"\.(?:md|txt|rst)$|^docs/")),
    ("config", re.compile(r"\.(?:json|yml|yaml|toml|ini|example)$")),
    ("code", re.compile(r".")),
)
def _get_file_counts(root: Path) -> dict[str, int]:
    """Get line counts for each file from git at HEAD."""
    counts: dict[str, int] = {}
    for row in gitfiles.out(root, "grep", "-I", "-c", "", "HEAD", timeout=120).splitlines():
        path, _, n = row[len("HEAD:"):].rpartition(":")
        if n.isdigit() and path not in (LIMITS_FILE, "CHANGELOG.md"):
            counts[path] = int(n)
    return counts


def _count_by_kind(counts: dict[str, int]) -> tuple[int, int, int, int]:
    """Count lines by kind: (code, docs, config, tests)."""
    kind_counts = {kind: 0 for kind, _ in KINDS}
    for path, n in counts.items():
        for kind, pattern in KINDS:
            if pattern.search(path):
                kind_counts[kind] += n
                break
    return kind_counts.get("code", 0), kind_counts.get("docs", 0), kind_counts.get("config", 0), kind_counts.get("tests", 0)


def line_totals(root: Path) -> tuple[int, int]:
    """The text lines at HEAD outside test files, then the test lines: the count limits check prints, and promote prints in its audit-coverage line (#2472).
    The limits file and the generated changelog are left out: they are not the weight."""
    counts = _get_file_counts(root)
    code, docs, config, tests = _count_by_kind(counts)
    return code + docs + config, tests


def read_limits(root: Path) -> dict:
    """The JSON object in docs/LIMITS.json, or {} when the file is missing, unreadable or not an object."""
    return saved_state.read(root / LIMITS_FILE)


STATE_KEYS = ("stateEntries", "stateBytes", "stateLogBytes", "statusSeconds")


def state_limits(root: Path | None = None) -> dict:
    """The state folder's ceilings in docs/LIMITS.json (#997). A key the file lacks reads as None, which switches its check off."""
    data = read_limits(root or local_config.OC_ROOT)
    return {key: data.get(key) for key in STATE_KEYS}


def check(root: Path) -> list[str]:
    """The lines to print: the count against the ceiling, with a warning when it is over, then the test line total, then the breakdown by kind. Nothing here fails a commit or a land."""
    (total, tests), cap = line_totals(root), read_limits(root).get("limit")
    cap = cap if isinstance(cap, int) else None  # the ceiling: None when the file is missing or has no number
    test_line = f"Test files hold {tests} lines, which are not in that count."
    counts = _get_file_counts(root)
    code, docs, config, tests_count = _count_by_kind(counts)
    kind_line = f"By kind: code {code}, docs {docs}, config {config}, tests {tests_count}."
    if cap is None:
        return [f"The repo holds {total} tracked lines and {LIMITS_FILE} has no readable ceiling.", test_line, kind_line]
    line = f"The repo holds {total} tracked lines against a ceiling of {cap}."
    if total > cap:
        line += f" It is {total - cap} over. This is a warning and blocks nothing: raise the number in {LIMITS_FILE} once the growth is accepted."
    return [line, test_line, kind_line]


def work_line(root: Path) -> str:
    """The work folder's entries and size against workEntries and workBytes in docs/LIMITS.json, with a warning when over; '' when it does not exist.
    A ceiling the file lacks is left out of the line and not compared."""
    work, data = repo_state.config().work, read_limits(root)
    if not work.is_dir():
        return ""
    entries, size = len(list(work.iterdir())), sum(f.lstat().st_size for f in work.rglob("*") if f.is_file() and not f.is_symlink())
    max_entries, max_bytes = (data.get(k) if isinstance(data.get(k), int) else None for k in ("workEntries", "workBytes"))
    against = ([f"{max_entries} entries"] if max_entries is not None else []) + ([f"{max_bytes / 2**20:.0f} MB"] if max_bytes is not None else [])
    line = f"The work folder {work} holds {entries} entries and {size / 2**20:.1f} MB" + (f", against {' and '.join(against)}." if against else ".")
    over = (max_entries is not None and entries > max_entries) or (max_bytes is not None and size > max_bytes)
    return line + (" It is over: move or delete what is done." if over else "")


def command_limits(argv: list[str]) -> int:
    if argv[:1] != ["check"] or len(argv) not in (1, 3) or (len(argv) == 3 and argv[1] != "--root"):
        print(USAGE)
        return 1
    top = subprocess.run(["git", "-C", argv[2] if len(argv) == 3 else ".", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode != 0:
        print("limits runs inside a git repository.")
        return 1
    repo = Path(top.stdout.strip())
    print("\n".join([*check(repo), *filter(None, [work_line(repo)])]))
    return 0


LIMITS = ("validationTurns", "maxBuilders")  # the two limits that size themselves to the room


def pin_of(name: str) -> int | None:
    """The owner's pinned number for a limit: a whole number from 1. Else None."""
    saved = setting(name)
    return saved if isinstance(saved, int) and not isinstance(saved, bool) and saved >= 1 else None


def is_fixed(name: str) -> bool:
    """True when the owner pinned the limit and listed it in fixedLimits."""
    fixed = setting("fixedLimits")
    return pin_of(name) is not None and isinstance(fixed, list) and name in fixed


def default_turns() -> int:
    """The ceiling for validations at once: the smaller of the cores divided by 3 and the GB divided by 5, each rounded down, at least 1.
    A 10 core 16 GB Mac gets 3, and the load, memory pressure and GitHub budget lower it below that."""
    try:
        gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**30
    except (ValueError, OSError, AttributeError):  # memory that cannot be read gets one turn
        gb = 0
    return max(1, min((os.cpu_count() or 1) // 3, gb // 5))


def state_file() -> Path:
    return failure_log.home() / "limits.json"


def start_of(name: str) -> int:
    """Where a limit begins: the pin, else 1 turn or the builder rule for this computer."""
    return pin_of(name) or (1 if name == "validationTurns" else local_config.max_builders())


def ceiling(name: str) -> int:
    """How far a limit may rise. Validations: default_turns(), or a saved maxBuilders
    when that is lower. Builders: the cores and memory rule, never below the start."""
    if name == "maxBuilders":
        return max(start_of(name), local_config.default_builders())
    saved = setting("maxBuilders")
    if isinstance(saved, bool) or not isinstance(saved, int) or saved < 1:
        return default_turns()
    return min(default_turns(), saved)


def limit(name: str) -> int:
    """The number a limit has now: a fixed pin as it stands, else the level the waits
    moved it to from its start, at least 1 and no higher than its ceiling or its pin."""
    start = start_of(name)
    if is_fixed(name):
        return start
    row = saved_state.read(state_file()).get(name)
    seen = isinstance(row, dict) and row.get("start") == start and isinstance(row.get("level"), int)
    return max(1, min(row["level"] if seen else start, max(ceiling(name), start)))


def limit_note(name: str) -> str:
    """One sentence for a pinned limit that a run adjusted or the owner fixed: the pin,
    the number used, why and how to fix it. '' otherwise."""
    pin, used = pin_of(name), limit(name)
    if pin is None or (used == pin and not is_fixed(name)):
        return ""
    if is_fixed(name):
        return f"{name} is pinned at {pin} and fixed, so {pin} is used."
    why = (saved_state.read(state_file()).get(name) or {}).get("why") or "the room"
    return (f"{name} is pinned at {pin} and {used} is used this run because of {why}; "
            f'the saved setting is unchanged. To keep {pin}, add "{name}" to fixedLimits '
            "in olivercode.local.json.")
