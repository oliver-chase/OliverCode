"""Each day's report figures: saved once by write_report, caught up by `olivercode report`, and
never replaced by a smaller or unknown one once known."""

from __future__ import annotations

import contextlib
import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

from lib import cmd_status as status, failure_log, local_config

day_of = status._day
def path() -> Path:
    return failure_log.home() / "report-days.json"
def _sum(values: list) -> float | None:
    return sum(known) if (known := [v for v in values if v is not None]) else None
def _gh_count(slugs: list[str], query: str) -> int | None:
    if not slugs:
        return None
    q = f"is:issue {' '.join(f'repo:{s}' for s in slugs)} {query}"
    cmd = ["gh", "api", "-X", "GET", "search/issues", "--jq", ".total_count", "-f", f"q={q}"]
    out = None
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    ok = out and out.returncode == 0 and out.stdout.strip().isdigit()
    return int(out.stdout.strip()) if ok else None
def rework(slug: str, stories: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split landed STORIES ({story, at, cost}) into those a later story of SLUG names, and those none does. gh's unanswered ones are in neither."""
    # shortcut: any later story whose text has the number counts, Blocked by lines included, upgrade to a fix-line match when a groom needs it
    fixed, clean = [], []
    for s in stories:
        later = _gh_count([slug], f'created:>={day_of(s["at"])} "#{s["story"].rsplit("-", 1)[-1]}"')
        if later is not None:
            (fixed if later else clean).append(s)
    return fixed, clean
def save_day(day: str, rows: list[dict] | None = None) -> dict:
    """Compute, merge and save DAY's figures from ROWS (kept log when unset) and gh; return them."""
    def merged(before, value):  # known over unknown, and not smaller
        if before is None or value is None:
            return before if value is None else value
        if isinstance(value, dict) and isinstance(before, dict):
            return value if sum(value.values()) >= sum(before.values()) else before
        return value if not isinstance(value, (int, float)) or value >= before else before
    rows = status.kept_rows() if rows is None else rows
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=local_config.zone()).timestamp()
    end = start + 86400
    mine = [r for r in rows if start <= status.epoch(r.get("at")) < end]
    slugs = list(dict.fromkeys(r["slug"] for r in rows if r.get("slug")))
    repos = [{"slug": s, "name": s.rsplit("/", 1)[-1]} for s in slugs]
    total = status.window_split([(start, end)], repos, rows)[0]["total"] if repos else {}
    models: dict[str, int] = {}
    for row in mine:
        if row.get("model") and row.get("kind") in status.KINDS:
            models[row["model"]] = models.get(row["model"], 0) + int(row.get("output") or 0)
    checks = [r for r in mine if r.get("check") == "validation"]
    stops = [status.stop_kind(str(r.get("reason") or ""))
             for r in mine if r.get("stage") == "stopped"]
    costed = [r for r in status.priced(mine) if "round" in r]
    figures = {"completed": _gh_count(slugs, f"is:closed reason:completed closed:{day}"),
               "added": _gh_count(slugs, f"created:{day}"),
               "not_planned": _gh_count(slugs, f"is:closed reason:not_planned closed:{day}"),
               "builder_tokens": _sum((total.get("builders") or {}).get("tokens", [])),
               "chat_tokens": _sum((total.get("chats") or {}).get("tokens", [])),
               "model_tokens": models or None,
               "active_hours": round(a / 3600, 1) if
               (a := _sum((total.get("builders") or {}).get("time", []))) is not None else None,
               "validation_seconds": _sum([r.get("seconds") for r in checks]) if checks else None,
               "validation_wait_seconds":
                   _sum([r.get("waited") for r in checks]) if checks else None,
               "stops": {name: stops.count(name) for name in set(stops)} or None,
               "cost": status._cost(mine) if costed else None}
    found = failure_log.read_json(path())
    found[day] = {k: merged(found.get(day, {}).get(k), v) for k, v in figures.items()}
    failure_log.write_private(path(), json.dumps(found, sort_keys=True))
    return found[day]
def _or_unknown(value, words=str) -> str:
    return words(value) if value is not None else "unknown"
def day_lines(record: dict | None) -> list[str]:
    if not record:
        return ["- No record is saved for this day."]
    keys = ("completed", "added", "not_planned")
    stories = ", ".join(f"{k} {_or_unknown(record.get(k))}" for k in keys)
    tokens = ", ".join(f"{n} {_or_unknown(record.get(k), status.token_words)}"
                       for n, k in (("builders", "builder_tokens"), ("chats", "chat_tokens")))
    models = sorted((record.get("model_tokens") or {}).items(), key=lambda kv: -kv[1])
    by_model = ", ".join(f"{m} {status.token_words(t)}" for m, t in models) or "unknown"
    active = _or_unknown(record.get("active_hours"), lambda h: f"{h:.1f} hours")
    ran, waited = record.get("validation_seconds"), record.get("validation_wait_seconds")
    validated = "unknown" if ran is None or waited is None else \
        f"{status.minutes(ran)} run, {status.minutes(waited)} waited"
    cost = _or_unknown(record.get("cost"), lambda c: f"${c:.2f} ({status.PRICE_NOTE})")
    stops = record.get("stops") or {}
    named = [name for name, n in stops.items() for _ in range(n)]
    return [f"- Stories: {stories}.", f"- Tokens: {tokens}.",
            f"- Tokens by model, output: {by_model}.", f"- Active builder hours: {active}.",
            f"- Validation: {validated}.",
            f"- Stops by reason: {status._counts(named) or 'none recorded'}.",
            f"- Recorded cost: {cost}."]

def command_report(argv: list[str]) -> int:
    days = 7
    if len(argv) == 2 and argv[0] == "--days" and argv[1].isdigit() and int(argv[1]):
        days, argv = int(argv[1]), []
    if argv:
        print("Usage: olivercode report [--days N]")
        return 1
    wanted = [day_of(time.time() - 86400 * n) for n in range(1, days + 1)]
    saved = failure_log.read_json(path())
    lines = ["# Daily report figures", ""]
    for day in wanted:
        if day not in saved:
            with contextlib.suppress(Exception):  # unread stays unknown; the rest still prints
                saved[day] = save_day(day)
        lines += ["", f"## {day}", *day_lines(saved.get(day))]
    print("\n".join(lines))
    return 0
