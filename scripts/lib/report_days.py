"""Each day's report figures: saved once by write_report, caught up by `olivercode report`, and
never replaced by a smaller or unknown one once known. Also a repo's speed and cost figures for
any recent days, which `olivercode report` shares the same figures with."""

from __future__ import annotations

import contextlib
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import claims, failure_log, figures, gh_budget, intake, local_config, saved_state, status_rows, usage_sessions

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
def repair_issues(slug: str, since: str) -> list[dict] | None:
    """SLUG's issues made on or after the day SINCE, as {number, made, repairs}: repairs are the stories their Repairs line names. None when gh cannot answer."""
    got = claims.gh(["api", "-X", "GET", "search/issues", "--paginate", "--jq", ".items[] | [.number, .created_at[:10], .body // \"\"] | @json",
                           "-f", f"q=is:issue repo:{slug} created:>={since}", "-f", "per_page=100"])
    if got.returncode != 0:
        return None
    return [{"number": n, "made": made, "repairs": intake.repairs(body)}
            for n, made, body in (json.loads(line) for line in got.stdout.splitlines() if line.startswith("["))]


def rework(issues: list[dict] | None, stories: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split landed STORIES ({story, at, cost}) into those a later issue of ISSUES names in its Repairs line, and those none does.
    None for ISSUES, when gh could not answer, leaves every story in neither."""
    fixed, clean = [], []
    if issues is None:
        return fixed, clean
    for s in stories:
        number = int(s["story"].rsplit("-", 1)[-1])
        later = any(i["number"] != number and i["made"] >= figures.day(s["at"]) and number in i["repairs"] for i in issues)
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
    every = list(usage_sessions.json_objects(status_rows.kept_lines())) if rows is None else rows  # every row; the check rows are the validation figures
    rows = [r for r in every if "check" not in r]
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=local_config.zone()).timestamp()
    end = start + 86400
    mine = [r for r in rows if start <= figures.epoch(r.get("at")) < end]
    slugs = list(dict.fromkeys(r["slug"] for r in rows if r.get("slug")))
    repos = [{"slug": s, "name": s.rsplit("/", 1)[-1]} for s in slugs]
    total = figures.window_split([(start, end)], repos, rows)[0]["total"] if repos else {}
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
    days, explicit = 7, False
    if len(argv) == 2 and argv[0] == "--days" and argv[1].isdigit() and int(argv[1]):
        days, argv, explicit = int(argv[1]), [], True
    if argv:
        print("Usage: olivercode report [--days N]")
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
                           (now < day_end and saved[day].get("saved_at", 0) < day_end))
        if should_recompute:
            with contextlib.suppress(Exception):  # unread stays unknown; the rest still prints
                saved[day] = save_day(day)
        lines += ["", f"## {day}", *day_lines(saved.get(day))]
    if explicit:  # --days N also answers the window's speed and cost, per tracked repo
        slugs = list(dict.fromkeys(r["slug"] for r in status_rows.kept_rows() if r.get("slug")))
        for slug in slugs:
            lines += ["", f"## {slug}", *speed_lines(slug, days, now)]
    print("\n".join([*lines, "", *used_lines()]))
    return 0


def used_lines() -> list[str]:
    """Each command and skill with the day it last ran and its count, then the ones never used since recording began."""
    found = saved_state.read(saved_state.path("used.json"))
    names = saved_state.used_names()
    since = found.get("since")
    lines = ["## Last used", "", f"Recording began {since}." if since else "Nothing is recorded yet."]
    lines += [f"- {name}: last {use['last']}, {use['n']} time(s)." for name, use in sorted(found.items())
              if name in names and isinstance(use, dict) and "last" in use and "n" in use]
    unused = [n for n in names if not isinstance(found.get(n), dict)]
    return lines + ([f"Never used since then: {', '.join(unused)}."] if since and unused else [])


def speed_lines(repo: str, days: int, now: float) -> list[str]:
    name = repo.rsplit("/", 1)[-1].lower()
    every = status_rows.kept_rows()
    slugs = [str(r["slug"]) for r in every if r.get("slug")
             and name in (str(r.get("repo")).lower(), r["slug"].rsplit("/", 1)[-1].lower())]
    slug = slugs[-1] if slugs else repo
    names = {name, slug.rsplit("/", 1)[-1].lower()}
    names |= {str(r["repo"]).lower() for r in every
              if r.get("repo") and str(r.get("slug")).lower() == slug.lower()}
    rows = [r for r in every if intake.runner(r) == "drain"
            and (str(r["slug"]).lower() == slug.lower() if r.get("slug")
                 else str(r.get("repo")).lower() in names)]
    zone = local_config.zone()
    today = datetime.fromtimestamp(now, timezone.utc).astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)

    def midnight(back: int) -> int:  # the local midnight `back` days ago, so a clock change makes a 23 or 25 hour day
        wall = today - timedelta(days=back)
        return int((wall.replace(tzinfo=zone) if zone else wall.astimezone()).timestamp())

    start = midnight(days - 1)
    if not any(r.get("stage") == "landed" and figures.epoch(r.get("at")) >= start for r in rows):
        return [f"No story landed in {repo} in the last {days} day(s)."]
    if days == 1:
        windows = [(at, min(at + 7200, now)) for at in range(start, int(now), 7200)]
    else:
        edges = [midnight(back) for back in range(days - 1, -2, -1)]
        windows = [(a, min(b, now)) for a, b in zip(edges, edges[1:]) if a < now]
    splits = figures.window_split(windows, [{"slug": slug, "name": name}], every)
    tagged = [(slug, r) for r in rows]
    stories, stops = figures.usage_stories(tagged), figures.usage_stops(tagged)
    lines = [f"Speed and cost for {slug}. GitHub closes count every machine, "
             "and every other figure is this machine's."]
    for (first, last), split in zip(windows, splits):
        if days > 1 or first == int(start):
            lines += ["", f"## {figures.minute(first)[:10]}",
                      f"Stories closed on GitHub, all machines: {_closed(slug, first)}."]
        mine = [r for r in rows if first <= figures.epoch(r.get("at")) < last]
        if days == 1 and mine:
            lines += ["", f"### From {figures.minute(first)}"]
        if mine:
            shown = figures.repo_figures(
                mine, [s for s in stories if first <= s["at"] < last],
                [r for _, r in stops if first <= figures.epoch(r.get("at")) < last])
            parts = figures.split_lines(split["repos"][slug], split["chats"])
            lines += ["This machine:", *(f"- {line}" for line in shown), *parts]
    prior_start = midnight(2 * days - 1)  # the week before the window, read from the same issues
    issues = repair_issues(slug, figures.day(prior_start))
    fixed, clean = rework(issues, [s for s in stories if start <= s["at"] < now])
    before = rework(issues, [s for s in stories if prior_start <= s["at"] < start])
    made = [i["made"] for i in issues or [] if i["repairs"]]
    measurable = bool(made) and min(made) <= figures.day(now - 86400 * figures.TREND_DAYS)
    return lines + ["", *figures.rework_lines(fixed, clean, before, measurable), "", *_chat_lines(every, start, now)]


def _closed(slug: str, first: float) -> str:
    found = _gh_count([slug], f"is:closed reason:completed closed:{_utc_range(first)}")
    return "unknown" if found is None else str(found)


def _chat_lines(rows: list[dict], start: float, now: float) -> list[str]:
    """Each chat session's tokens and dollars from `start`, largest first."""
    drained = {r["session"] for r in rows if r.get("session") and intake.runner(r) == "drain"}
    spent: dict = {}
    seen: set = set()
    for path in usage_sessions.recent(local_config.claude_dir() / "projects", start, [now], []):
        session = usage_sessions.session_of(path)
        if session in drained:
            continue
        try:
            for at, message, cwd in usage_sessions.messages(path):
                if not start <= at <= now or (message.get("id") in seen and message.get("id")):
                    continue
                seen.add(message.get("id"))
                one = spent.setdefault(session, {"tokens": 0, "dollars": 0.0, "gap": False,
                                                 "folder": cwd.rsplit("/", 1)[-1]})
                used = sum(int(message["usage"].get(f) or 0)
                           for f in usage_sessions.TOKENS.values())
                price = usage_sessions.price(message)
                one["tokens"] += used
                one["dollars"] += price or 0
                one["gap"] |= bool(used) and price is None
        except OSError:
            continue
    lines = ["## Chat sessions on this machine",
             f"Dollars are {figures.PRICE_NOTE}, estimated from each transcript at the rates "
             f"of {usage_sessions.RATES_DATE}."]
    for session, one in sorted(spent.items(), key=lambda kv: (-kv[1]["dollars"], kv[0])):
        if one["tokens"]:
            lines.append(f"- {session[:8]} in {one['folder']}: ${one['dollars']:.2f}"
                         f"{' (partial)' if one['gap'] else ''}, "
                         f"{figures.token_words(one['tokens'])}.")
    return lines if len(lines) > 2 else [*lines, "- Nothing."]
