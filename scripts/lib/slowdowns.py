"""What cmd_land and cmd_drain read of validation time: the validation limit and the drain's pace."""

from __future__ import annotations

import datetime
import statistics
import time

from lib import agent_loop

VALIDATION_BUDGET = 300  # seconds, the longest cmd_land lets one validation take


def _since(seconds: float) -> str:
    """The run log stamp `seconds` before now."""
    then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    return then.strftime("%Y-%m-%dT%H:%M:%SZ")


def run_pace(landed: int, began: float, slug: str, sessions: int = 1) -> dict:
    """The landings per hour of the run of `slug` that began at `began`, and the median seconds and test
    processes of its repo's full test runs (at least half the most tests any of them ran). A figure with
    no run is left out, and {} when the run log cannot be read. A run that started no session and landed none is marked `idle`."""
    seconds = max(time.time() - began, 60)
    try:
        start = _since(seconds)
        runs = [r for r in agent_loop.run_log_rows() if r.get("check") == "validation"
                and r.get("at", "") >= start and r.get("exit") == 0 and r.get("tests")
                and str(r.get("slug", "")).lower() == slug.lower()]
    except Exception:  # noqa: BLE001 -- a figure never hides the run's end
        return {}
    pace: dict = {"perHour": round(landed * 3600 / seconds, 1), **({"idle": True} if not sessions and not landed else {})}
    full = [r for r in runs if r["tests"] * 2 >= max(x["tests"] for x in runs)]
    for key, field in (("smokeSeconds", "seconds"), ("processes", "processes")):
        if values := [r[field] for r in full if r.get(field)]:
            pace[key] = statistics.median(values)
    return pace


def pace_said(pace: dict) -> str:
    """The closing line's pace figures, or "" when the run measured no test seconds. An idle run says so."""
    if pace.get("idle"):
        return " Idle: no session started."
    if "smokeSeconds" not in pace:
        return ""
    return (f" Pace: {pace['perHour']:g} landings per hour, tests {pace['smokeSeconds']:g}s on "
            f"{pace.get('processes', 0):g} processes.")
