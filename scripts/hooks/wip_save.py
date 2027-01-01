#!/usr/bin/env python3
"""Claude Code Stop hook: snapshots uncommitted work under refs/wip/ at the end of a turn, at most once every 10 minutes per session.
A 2-second budget decides which trees start; the rest wait for the next save. It fails open with one stderr line on any error.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import saved_state, wip  # noqa: E402
from lib.failure_log import failed_open  # noqa: E402

INTERVAL_S = 600
BUDGET_S = 2.0


def _due(session: str, now: float) -> bool:
    """True when this session has not saved in the last INTERVAL_S, and records this save."""
    path = saved_state.path("wip-last.json")
    marks = saved_state.read(path)
    if now - float(marks.get(session, 0) or 0) < INTERVAL_S:
        return False
    marks = {k: v for k, v in marks.items() if isinstance(v, (int, float)) and now - v < 7 * 86400}
    marks[session] = now
    saved_state.write(path, marks)
    return True


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    session = str(data.get("session_id") or "")
    cwd = Path(str(data.get("cwd") or os.getcwd()))
    if session and cwd.is_dir() and _due(session, time.time()):
        wip.save(cwd, session, budget=BUDGET_S, say=False)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 -- a broken save must never stop a turn
        failed_open("wip_save", exc)
        raise SystemExit(0)
