"""Each day's report figures: saved once by write_report, caught up by `olivercode report`, and
never replaced by a smaller or unknown one once known. Also a repo's speed and cost figures for
any recent days, which `olivercode report` shares the same figures with."""

from __future__ import annotations

import contextlib
import json
import re
import statistics
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import agent_loop, cmd_dispatch, cmd_status as status, failure_log, intake, local_config, usage_sessions

MIN_COMPARE = 5  # shortcut: five answered stories before a share prints, as fewer swing on one story, upgrade if the share proves noisy at this size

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
    if not stories:
        return fixed, clean
    first = min(day_of(s["at"]) for s in stories)
    got = cmd_dispatch.gh(["api", "-X", "GET", "search/issues", "--paginate", "--jq", ".items[] | [.number, .created_at[:10], .title, .body // \"\"] | @json",
                           "-f", f"q=is:issue repo:{slug} created:>={first}", "-f", "per_page=100"])
    if got.returncode != 0:  # unanswered stays in neither
        return fixed, clean
    issues = [json.loads(line) for line in got.stdout.splitlines() if line.startswith("[")]
    for s in stories:
        number = int(s["story"].rsplit("-", 1)[-1])
        named = re.compile(rf"#{number}(?!\d)")
        later = any(n != number and made >= day_of(s["at"]) and named.search(f"{title} {body}") for n, made, title, body in issues)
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
    days, explicit = 7, False
    if len(argv) == 2 and argv[0] == "--days" and argv[1].isdigit() and int(argv[1]):
        days, argv, explicit = int(argv[1]), [], True
    if argv:
        print("Usage: olivercode report [--days N]")
        return 1
    now = time.time()
    wanted = [day_of(now - 86400 * n) for n in range(1, days + 1)]
    saved = failure_log.read_json(path())
    lines = ["# Daily report figures", ""]
    for day in wanted:
        if day not in saved or any(saved[day].get(k) is None for k in ("completed", "added", "not_planned")):  # a day saved while GitHub was unreadable
            with contextlib.suppress(Exception):  # unread stays unknown; the rest still prints
                saved[day] = save_day(day)
        lines += ["", f"## {day}", *day_lines(saved.get(day))]
    if explicit:  # --days N also answers the window's speed and cost, per tracked repo
        slugs = list(dict.fromkeys(r["slug"] for r in status.kept_rows() if r.get("slug")))
        for slug in slugs:
            lines += ["", f"## {slug}", *speed_lines(slug, days, now)]
    print("\n".join(lines))
    return 0


def speed_lines(repo: str, days: int, now: float) -> list[str]:
    name = repo.rsplit("/", 1)[-1].lower()
    every = status.kept_rows()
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
    kept = _summaries(names, start)
    if not any(r.get("stage") == "landed" and status.epoch(r.get("at")) >= start for r in rows) \
            and not any(s["landed"] for _, s in kept):
        return [f"No story landed in {repo} in the last {days} day(s)."]
    # a summed window stands for its raw rows, so none is counted twice
    first = min((status.epoch(r.get("at")) for r in rows if status.epoch(r.get("at"))), default=now)
    kept = [(at, s) for at, s in kept if at < first]
    cut = max((at + agent_loop.SUMMARY_SECONDS for at, _ in kept), default=0)
    rows = [r for r in rows if status.epoch(r.get("at")) >= cut]
    if days == 1:
        windows = [(at, min(at + 7200, now)) for at in range(start, int(now), 7200)]
    else:
        edges = [midnight(back) for back in range(days - 1, -2, -1)]
        windows = [(a, min(b, now)) for a, b in zip(edges, edges[1:]) if a < now]
    splits = status.window_split(windows, [{"slug": slug, "name": name}], every)
    tagged = [(slug, r) for r in rows]
    stories, stops = status.usage_stories(tagged), status.usage_stops(tagged)
    lines = [f"Speed and cost for {slug}. GitHub closes count every machine, "
             "and every other figure is this machine's."]
    for (first, last), split in zip(windows, splits):
        if days > 1 or first == int(start):
            lines += ["", f"## {status.minute(first)[:10]}",
                      f"Stories closed on GitHub, all machines: {_closed(slug, first)}."]
        mine = [r for r in rows if first <= status.epoch(r.get("at")) < last]
        summed = [s for at, s in kept if first <= at < last]
        if days == 1 and (mine or summed):
            lines += ["", f"### From {status.minute(first)}"]
        if summed:
            lines += _summed_lines(summed)
        if mine:
            figures = status.repo_figures(
                mine, [s for s in stories if first <= s["at"] < last],
                [r for _, r in stops if first <= status.epoch(r.get("at")) < last])
            parts = status.split_lines(split["repos"][slug], split["chats"])
            lines += ["This machine:", *(f"- {line}" for line in figures), *parts]
    return lines + ["", *_rework_lines(slug, stories), "", *_chat_lines(every, start, now)]


def _rework_lines(slug: str, stories: list[dict]) -> list[str]:
    """How often this window's landed stories needed a fix, and what a story that stayed fixed cost."""
    # shortcut: stories in the 2-hour summaries carry no story number, so they are not counted, upgrade when the summaries keep one
    fixed, clean = rework(slug, stories)
    if len(fixed) + len(clean) < MIN_COMPARE:
        return ["## Rework", f"Too little history to compare: fewer than {MIN_COMPARE} landed "
                "stories have an answer."]
    known = [s["cost"] for s in clean if s["cost"] is not None]
    cost = f"${sum(known) / len(known):.2f} ({status.PRICE_NOTE}), over {len(known)}" if known else "unknown"
    return ["## Rework", f"- Landed stories that needed a fix: {len(fixed)} of {len(fixed) + len(clean)}.",
            f"- Cost per story that did not: {cost}."]


def _summaries(names: set, start: float) -> list[tuple[float, dict]]:
    try:
        text = (failure_log.home() / "run-summary.jsonl").read_text(encoding="utf-8")
    except OSError:
        return []
    found = [(status.epoch(s.get("window")), s)
             for s in agent_loop.json_objects(text.splitlines()) if s.get("repo") in names]
    return [(at, s) for at, s in found if at >= start]


def _summed_lines(summed: list[dict]) -> list[str]:
    total = {key: sum(s[key] for s in summed)
             for key in ("landed", "stopped", "already_met", "test_added", "other_added")}
    took = [s["claim_to_land_minutes"] for s in summed if s["claim_to_land_minutes"] is not None]
    cost = sum(m["cost"] for s in summed for m in s["models"].values())
    reasons: dict = {}
    for window in summed:
        for reason, count in window["stop_reasons"].items():
            reasons[reason] = reasons.get(reason, 0) + count
    return ["This machine, from the 2-hour summaries:",
            f"- Stories landed: {total['landed']}, stopped: {total['stopped']}, "
            f"already met: {total['already_met']}.",
            "- Median minutes from claim to landing, over the windows: "
            f"{statistics.median(took) if took else 'unknown'}.",
            f"- Reported cost: ${cost:.2f} ({status.PRICE_NOTE}). Lines added: "
            f"{total['test_added']} test and {total['other_added']} other.",
            "- Stops by reason: "
            f"{', '.join(f'{k} {v}' for k, v in reasons.items()) or 'none recorded'}."]


def _closed(slug: str, first: float) -> str:
    stamps = [datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
              for at in (first, first + 86399)]
    found = _gh_count([slug], f"is:closed reason:completed closed:{stamps[0]}..{stamps[1]}")
    return "unknown" if found is None else str(found)


def _chat_lines(rows: list[dict], start: float, now: float) -> list[str]:
    """Each chat session's tokens and dollars from `start`, largest first."""
    drained = {r["session"] for r in rows if r.get("session") and intake.runner(r) == "drain"}
    spent: dict = {}
    seen: set = set()
    for path in usage_sessions._recent(local_config.claude_dir() / "projects", start, [now], []):
        session = usage_sessions._session(path)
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
             f"Dollars are {status.PRICE_NOTE}, estimated from each transcript at the rates "
             f"of {usage_sessions.RATES_DATE}."]
    for session, one in sorted(spent.items(), key=lambda kv: (-kv[1]["dollars"], kv[0])):
        if one["tokens"]:
            lines.append(f"- {session[:8]} in {one['folder']}: ${one['dollars']:.2f}"
                         f"{' (partial)' if one['gap'] else ''}, "
                         f"{status.token_words(one['tokens'])}.")
    return lines if len(lines) > 2 else [*lines, "- Nothing."]
