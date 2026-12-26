"""One shared local copy of a GitHub Project board's item list, for every agent on this machine, so reads share one GraphQL budget (`gh_budget.py`).
A stale copy is refreshed by one process under a file lock while the others wait, and a write to the board calls `invalidate`."""

from __future__ import annotations

import fcntl
import time
from pathlib import Path

try:
    from lib import gh_budget, saved_state
except ImportError:  # loaded bare, with scripts/lib on the path (batch_project.py and check_board_hygiene.py)
    import gh_budget
    import saved_state

FRESH_SECONDS = 600


def _path(owner: str, number) -> Path:
    return saved_state.path(f"board-{owner}-{number}.json")


def _fresh(path: Path) -> bool:
    try:
        return time.time() - path.stat().st_mtime < FRESH_SECONDS
    except OSError:
        return False


def read(owner: str, number, fetch, use_cache: bool = True) -> list:
    """The board's items: the shared copy when under ten minutes old, else one locked refresh through `fetch`."""
    path = _path(owner, number)
    if use_cache and _fresh(path):
        return gh_budget.saved_list(path, "items")
    gh_budget.home().mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # a second agent waits here, then reads what the first one fetched
        if use_cache and _fresh(path):
            return gh_budget.saved_list(path, "items")
        items = fetch()
        saved_state.write(path, {"items": items})  # swapped in whole, so a lock-free reader never sees half a file
        return items


def invalidate() -> None:
    """Mark every cached board stale after a write."""
    home = gh_budget.home()
    for stem in {p.stem for pattern in ("board-*.json", "board-*.lock") for p in home.glob(pattern)}:
        with open(home / f"{stem}.lock", "w") as lock:  # the lock may not exist yet beside an old copy
            fcntl.flock(lock, fcntl.LOCK_EX)  # wait for a refresh in flight, so its write cannot land after this unlink
            (home / f"{stem}.json").unlink(missing_ok=True)
