"""Each day's report figures: saved once by write_report, caught up by `olivercode report`, and
never replaced by a smaller or unknown one once known."""

from __future__ import annotations

import contextlib
import time
from datetime import datetime, timezone
from pathlib import Path

from lib import cmd_status, failure_log, figures, gh_budget, local_config, saved_state, status_rows, usage_sessions

def path() -> Path:
    return failure_log.home() / "report-days.json"
def _sum(values: list) -> float | None:
    return sum(known) if (known := [v for v in values if v is not None]) else None
def _gh_count(slugs: list[str], query: str) -> int | None:
    if not slugs:
        return None
    q = f"is:issue {' '.join(f'repo:{s}' for s in slugs)} {query}"
    out = gh_budget.run(["api", "-X", "GET", "search/issues", "--jq", ".total_count", "-f", f"q={q}"])
    return int(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip().isdigit() else None
def _utc_range(first: float) -> str:
    stamps = [datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
              for at in (first, first + 86399)]
    return f"{stamps[0]}..{stamps[1]}"
def _window(day: str) -> tuple[float, float]:
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=local_config.zone()).timestamp()
    return start, start + 86400


def usage_totals(days: list[str], rows: list[dict]) -> dict[str, dict]:
    """The usage split of each of DAYS from the run-log ROWS' repos and the transcripts, which are read once for all of them."""
    slugs = list(dict.fromkeys(r["slug"] for r in rows if r.get("slug")))
    if not slugs:
        return {day: {} for day in days}
    repos = [{"slug": s, "name": s.rsplit("/", 1)[-1]} for s in slugs]
    splits = figures.window_split([_window(day) for day in days], repos, rows)
    return {day: split["total"] for day, split in zip(days, splits)}


def save_day(day: str, rows: list[dict] | None = None, total: dict | None = None) -> dict:
    """Compute, merge and save DAY's figures from ROWS (kept log when unset), gh and TOTAL, its usage split when already read; return them."""
    def merged(before, value):  # known over unknown, and not smaller
        if before is None or value is None:
            return before if value is None else value
        if isinstance(value, dict) and isinstance(before, dict):
            return value if sum(value.values()) >= sum(before.values()) else before
        return value if not isinstance(value, (int, float)) or value >= before else before
    every = list(usage_sessions.json_objects(status_rows.kept_lines())) if rows is None else rows  # every row; the check rows are the validation figures
    rows = [r for r in every if "check" not in r]
    start, end = _window(day)
    mine = [r for r in rows if start <= figures.epoch(r.get("at")) < end]
    slugs = list(dict.fromkeys(r["slug"] for r in rows if r.get("slug")))
    if total is None:
        total = usage_totals([day], rows)[day]
    models: dict[str, int] = {}
    for row in mine:
        if row.get("model") and row.get("kind") in figures.KINDS:
            models[row["model"]] = models.get(row["model"], 0) + int(row.get("output") or 0)
    checks = [r for r in every if r.get("check") == "validation" and start <= figures.epoch(r.get("at")) < end]
    stops = [figures.stop_kind(str(r.get("reason") or ""), str(r.get("code") or ""))
             for r in mine if r.get("stage") == "stopped"]
    costed = [r for r in figures.priced(mine) if "round" in r]
    builds = [r for r in mine if r.get("kind") == "build"]
    utc_range = _utc_range(start)
    values = {"completed": _gh_count(slugs, f"is:closed reason:completed closed:{utc_range}"),
               "added": _gh_count(slugs, f"created:{utc_range}"),
               "not_planned": _gh_count(slugs, f"is:closed reason:not_planned closed:{utc_range}"),
               "builder_tokens": _sum((total.get("builders") or {}).get("tokens", [])),
               "builder_calls": len(builds),
               "turn_limit_calls": sum(r.get("stop") == "max_turns" for r in builds),
               "chat_tokens": _sum((total.get("chats") or {}).get("tokens", [])),
               "model_tokens": models or None,
               "active_hours": round(a / 3600, 1) if
               (a := _sum((total.get("builders") or {}).get("time", []))) is not None else None,
               "validation_seconds": _sum([r.get("seconds") for r in checks]) if checks else None,
               "validation_wait_seconds":
                   _sum([r.get("waited") for r in checks]) if checks else None,
               "stops": {name: stops.count(name) for name in set(stops)} or None,
               "cost": figures.row_cost(mine) if costed else None}
    found = saved_state.read(path())
    found[day] = {k: merged(found.get(day, {}).get(k), v) for k, v in values.items()}
    found[day]["saved_at"] = time.time()
    saved_state.write(path(), found)
    return found[day]
def _or_unknown(value, words=str) -> str:
    return words(value) if value is not None else "unknown"
def day_lines(record: dict | None) -> list[str]:
    if not record:
        return ["- No record is saved for this day."]
    keys = ("completed", "added", "not_planned")
    stories = ", ".join(f"{k} {_or_unknown(record.get(k))}" for k in keys)
    tokens = ", ".join(f"{n} {_or_unknown(record.get(k), figures.token_words)}"
                       for n, k in (("builders", "builder_tokens"), ("chats", "chat_tokens")))
    models = sorted((record.get("model_tokens") or {}).items(), key=lambda kv: -kv[1])
    by_model = ", ".join(f"{m} {figures.token_words(t)}" for m, t in models) or "unknown"
    done, spent = record.get("completed"), record.get("builder_tokens")
    if done == 0:
        per_story = "no completed story"
    elif done is None or spent is None:
        per_story = "unknown"
    else:
        per_story = f"{figures.token_words(spent / done)} per completed story"
    calls, turned = record.get("builder_calls"), record.get("turn_limit_calls")
    if calls is None or turned is None:
        share = "unknown"
    elif not calls:
        share = "no builder calls"
    else:
        share = f"{turned / calls * 100:.0f} percent of {calls} builder calls"
    active = _or_unknown(record.get("active_hours"), lambda h: f"{h:.1f} hours")
    ran, waited = record.get("validation_seconds"), record.get("validation_wait_seconds")
    validated = "unknown" if ran is None or waited is None else \
        f"{figures.minutes(ran)} run, {figures.minutes(waited)} waited"
    cost = _or_unknown(record.get("cost"), figures.cost_words)
    stops = record.get("stops") or {}
    named = [name for name, n in stops.items() for _ in range(n)]
    return [f"- Stories: {stories}.", f"- Tokens: {tokens}.",
            f"- Builder efficiency: {per_story}; turn-limit share: {share}.",
            f"- Tokens by model, output: {by_model}.", f"- Active builder hours: {active}.",
            f"- Validation: {validated}.",
            f"- Stops by reason: {figures.count_words(named) or 'none recorded'}.",
            f"- Recorded cost: {cost}."]

def today_line(now: float, rows: list[dict]) -> str:
    """'Today: drain $X, chats $Y, total $Z (API-price dollars).' The drain is the run log's rounds in ROWS since local midnight, the chats the transcripts'
    replies since then. Chats read partial when a transcript cannot be read or the pass runs out of time."""
    start = datetime.strptime(figures.day(now), "%Y-%m-%d").replace(tzinfo=local_config.zone()).timestamp()
    drain = figures.row_cost([r for r in rows if figures.epoch(r.get("at")) >= start])
    state, partial = usage_sessions.day_spend({}, start, 30)  # shortcut: one pass over the day's transcripts within 30 seconds, else chats read partial; upgrade with a saved reading if busy days read partial
    chats = sum(state["sessions"].values())
    return (f"Today: drain {figures.dollar_words(drain)}, chats {figures.dollar_words(chats)}{' (partial)' if partial else ''}, "
            f"total {figures.dollar_words(drain + chats)} (API-price dollars).")


def command_report(argv: list[str]) -> int:
    days = 7
    if argv == ["--run"]:
        try:
            print(cmd_status.report_path().read_text(encoding="utf-8"), end="")
        except OSError:
            print("No heads down run report is saved.")
        return 0
    if len(argv) == 2 and argv[0] == "--since":
        try:
            hours = float(argv[1])
        except ValueError:
            hours = 0
        if hours > 0:
            now = time.time()
            print(cmd_status.report_text(cmd_status.period_record(hours, now, failure_log.run_log_rows())), end="")
            return 0
    if len(argv) == 2 and argv[0] == "--days" and argv[1].isdigit() and int(argv[1]):
        days, argv = int(argv[1]), []
    if argv:
        print("Usage: olivercode report [--days N | --run | --since HOURS]")
        return 1
    now = time.time()
    wanted = [figures.day(now - 86400 * n) for n in range(1, days + 1)]
    saved = saved_state.read(path())
    lines = ["# Daily report figures", "", today_line(now, failure_log.run_log_rows())]
    for day in wanted:
        day_start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=local_config.zone()).timestamp()
        day_end = day_start + 86400
        should_recompute = (day not in saved or
                           any(saved[day].get(k) is None for k in ("completed", "added", "not_planned")) or
                           saved[day].get("saved_at", 0) < day_end)
        if should_recompute:
            with contextlib.suppress(Exception):  # unread stays unknown; the rest still prints
                saved[day] = save_day(day)
        lines += ["", f"## {day}", *day_lines(saved.get(day))]
    print("\n".join(lines))
    return 0
