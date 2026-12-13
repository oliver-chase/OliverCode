"""The heads down run's record on disk and the spend it adds up, which a drain, the run and the settle reader each look at."""

from __future__ import annotations

import json
from pathlib import Path

from lib import agent_loop, failure_log, figures, run_lock, saved_state

CAP_REACHED = "The spending cap was reached."
_rows_cache: dict = {}


def record_path() -> Path:
    return saved_state.path("headsdown/run.json")


def read() -> dict:
    """The newest run's record, or {} when none can be read."""
    return saved_state.read(record_path())


def active(now: float) -> dict:
    """The record of the run in progress, or {}. A run whose process is gone or silent, as after a computer restart, is not in progress."""
    record = read()
    return {} if not record or record.get("ended") or run_lock.dead_reason(record, now) else record


def rows() -> list[dict]:
    """agent_loop.run_log_rows(), parsed again only when the live log has changed."""
    path = failure_log.home() / "run-log.jsonl"
    try:
        stat = path.stat()
    except OSError:
        return agent_loop.run_log_rows()
    key = (path, stat.st_mtime_ns, stat.st_size)
    if _rows_cache.get("key") != key:
        _rows_cache.update(key=key, rows=agent_loop.run_log_rows())
    return _rows_cache["rows"]


def run_rows(record: dict):
    """(key, row) for each builder and reader row written since the start, for a repo in scope or naming none."""
    scope = {"", *(repo["slug"] for repo in record["repos"])}
    for row in rows():
        if ("round" not in row or row.get("slug", "") not in scope
                or figures.epoch(row.get("at")) < int(record["start"])):
            continue
        yield json.dumps(row, sort_keys=True), row


def read_spend(record: dict, counted: set) -> None:
    """Add to the record's total each builder and reader row written since the start, for a repo in scope or naming none, that `counted` does not hold yet.
    The total is kept, so a row the run log later rolls away stays counted. A row with no cost marks the total partial."""
    for key, row in run_rows(record):
        if key in counted:
            continue
        counted.add(key)
        if row.get("cost_usd") is None:
            record["partial"] = True
        else:
            record["spent"] += float(row["cost_usd"])
