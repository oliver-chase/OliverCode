"""`olivercode speed REPO`: the heads down report's speed and cost figures for any recent days."""

from __future__ import annotations

import statistics
import subprocess
import time
from datetime import datetime, timedelta, timezone

from lib import agent_loop, cmd_status as status, failure_log, intake, local_config, report_days, usage_sessions

USAGE = "Usage: olivercode speed REPO [--days N]"
MIN_COMPARE = 5  # shortcut: five answered stories before a share prints, as fewer swing on one story, upgrade if the share proves noisy at this size


def command_speed(argv: list[str]) -> int:
    days = 7
    if len(argv) == 3 and argv[1] == "--days" and argv[2].isdigit() and int(argv[2]):
        days, argv = int(argv[2]), argv[:1]
    if len(argv) != 1 or argv[0].startswith("-"):
        print(USAGE)
        return 1
    print("\n".join(speed_lines(argv[0].rstrip("/"), days, time.time())))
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
    fixed, clean = report_days.rework(slug, stories)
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
    query = f"repo:{slug} is:issue is:closed reason:completed closed:{stamps[0]}..{stamps[1]}"
    try:
        found = subprocess.run(
            ["gh", "api", "-X", "GET", "search/issues", "-f", f"q={query}", "--jq", ".total_count"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return found.stdout.strip() if found.returncode == 0 else "unknown"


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
