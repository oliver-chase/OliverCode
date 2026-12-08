"""The GitHub cost ledger: what each gh call spent, kept in ~/.olivercode/gh-cost.jsonl for 24 hours, the report of the last
hour's spend, and the fair-share hold `scripts/hooks/gh_guard.py` puts on a session that spends over its share. Built on
gh_budget.py's points reading. Standard library only.
"""

from __future__ import annotations

import json
import time

try:
    from lib import failure_log, gh_budget
    from lib.failure_log import home
except ImportError:  # loaded bare, with scripts/lib on the path
    import failure_log
    import gh_budget
    from failure_log import home


COST_LOG = "gh-cost.jsonl"
COST_KEEP = 86400
HOURLY_LIMIT = 5000


def _read_rows(now: float, window: int) -> list[dict]:
    rows = []
    try:
        for line in (home() / COST_LOG).read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if now - row.get("t", 0) <= window:
                rows.append(row)
    except OSError:
        pass
    return rows


def _row_age(line: str, now: float) -> float:
    try:
        return now - json.loads(line).get("t", now)
    except ValueError:
        return 0


def note_before(key: str, fetch=None, now: float | None = None) -> None:
    """Remember the GraphQL points, REST requests and reset time left before a gh call, keyed by the tool call. The reading is the one the refusal
    check just saved while it is under POINTS_TTL old, so up to that many seconds of other agents' spending can be charged to this
    call. Fails open."""
    try:
        now = now or time.time()
        path = home() / "gh-pending.json"
        left = gh_budget.points_reading(fetch, now)
        if "remaining" not in left:  # the read failed, so there is nothing to measure this call against
            return
        with failure_log.locked(path):
            try:
                pending = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pending = {}
            pending = {k: v for k, v in pending.items() if now - v["t"] < 600}
            pending[key] = {"t": now, "remaining": left["remaining"], "rest": left.get("rest"), "reset": left.get("reset")}
            failure_log.write_private(path, json.dumps(pending))
    except Exception:  # noqa: BLE001 -- fail open
        pass


def note_after(key: str, session: str, command: str, fetch=None, now: float | None = None) -> None:
    """Log what a finished gh call spent: the drop in REST requests since note_before, and the drop in GraphQL points only when the
    command spends points. A REST command is charged no points, so a drain's spend in the same window is not its. GitHub answers from
    more than one counter, each with its own reset time, so a drop between readings that name different resets is not charged.
    The figures are approximate when other agents spend GraphQL points at the same moment. One line per call in
    ~/.olivercode/gh-cost.jsonl, kept for 24 hours."""
    try:
        now = now or time.time()
        path = home() / "gh-pending.json"
        with failure_log.locked(path):
            pending = json.loads(path.read_text(encoding="utf-8"))
            before = pending.pop(key)
            failure_log.write_private(path, json.dumps(pending))
        left = gh_budget.points_reading(fetch, now, fresh=True)
        if "remaining" not in left:
            return
        # shortcut: a call whose two readings come from different counters is uncounted, upgrade when GitHub names the counter that answers
        same = before.get("reset") == left.get("reset")
        points = max(0, before["remaining"] - left["remaining"]) if same and gh_budget._guard().spends_points(command) else 0
        rest = max(0, before["rest"] - left["rest"]) if same and before.get("rest") is not None and left.get("rest") is not None else 0
        row = {"t": now, "session": session, "cmd": " ".join(command.split())[:60], "points": points, "rest": rest}
        log = home() / COST_LOG
        with failure_log.locked(log):
            try:
                lines = log.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            if lines and _row_age(lines[0], now) > COST_KEEP + 3600:  # the oldest line is over 25 hours old, so rewrite without old ones
                lines = [json.dumps(r) for r in _read_rows(now, COST_KEEP)]
                failure_log.write_private(log, "".join(l + "\n" for l in lines))
            failure_log.append_private(log, json.dumps(row) + "\n")
    except Exception:  # noqa: BLE001 -- fail open
        pass


def share_refusal(session: str, now: float | None = None, fetch=None) -> str:
    """Hold a session that has spent more than its fair share of the hour's points while others are also active. Only spend since
    GitHub's hourly count last reset counts, because GitHub's count starts again at each reset."""
    floor = gh_budget._floor()
    if not session or floor <= 0:
        return ""
    now = now or time.time()
    saved = gh_budget.points_reading(fetch, now)
    reset = saved.get("reset", 0)
    since = (reset if reset <= now else reset - 3600) if reset else 0
    rows = [r for r in _read_rows(now, 3600) if r["t"] >= since]
    sessions = {r["session"] for r in rows} | {session}
    if len(sessions) < 2:
        return ""
    share = (saved.get("limit", HOURLY_LIMIT) - floor) // len(sessions)
    mine = sum(r["points"] for r in rows if r["session"] == session)
    if mine <= share:
        return ""
    return (f"This session has spent {mine} GraphQL points this hour, over its share of {share} among {len(sessions)} "
            "active sessions, so it holds. See docs/RULES.md, Execution.")


def report(now: float | None = None, fetch=None) -> str:
    """GitHub's own GraphQL count and reset first, then the points and REST requests this machine's hooks saw spent in the last
    hour, each on its own line, then by session and by command."""
    now = now or time.time()
    left = gh_budget.points_reading(fetch, now, fresh=True)
    if "remaining" in left:
        when = time.strftime("%H:%M", time.localtime(left["reset"])) if left.get("reset") else "an unknown time"
        head = f"GitHub has {left['remaining']:,} of its {left.get('limit', HOURLY_LIMIT):,} GraphQL points left, and the hour resets at about {when}."
    else:
        head = "GitHub's GraphQL points could not be read just now."
    rows = _read_rows(now, 3600)
    if not rows:
        return f"{head}\nNo gh calls were costed in the last hour."
    graphql = sum(r.get("points", 0) for r in rows)
    rest = sum(r.get("rest", 0) for r in rows)
    out = [head,
           "Estimates below cover only the gh calls this machine's hooks saw, not drains, builders or other agents' calls.",
           f"{len(rows)} gh calls were costed in the last hour.",
           f"GraphQL: {graphql} of the {left.get('limit', HOURLY_LIMIT):,} hourly points, shared by gh project, gh issue and gh api graphql",
           f"REST: {rest} of the {HOURLY_LIMIT:,} hourly requests, used by gh api repos/..."]
    for title, key in (("By session", "session"), ("By command", "cmd")):
        totals: dict[str, list[int]] = {}
        for r in rows:
            pair = totals.setdefault(r[key], [0, 0])
            pair[0] += r.get("points", 0)
            pair[1] += r.get("rest", 0)
        out.append(f"{title} (GraphQL points, REST requests):")
        out += [f"  {g:5d}  {q:5d}  {name[:60]}" for name, (g, q) in sorted(totals.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))[:8]]
    return "\n".join(out)
