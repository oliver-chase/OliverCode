"""The one renderer of the run log's figures: time, tokens, dollars, speed, stops and each window's split. The daily report, the heads down report, the landing and watch lines and
the slowdown checks all word a figure here, so it reads the same everywhere. No model call.
"""

from __future__ import annotations

import re
import statistics
from datetime import datetime
from pathlib import Path

from lib import intake, local_config, usage_sessions

PRICE_NOTE = "API-price equivalent, not billed"  # the label on every dollar figure a build produces: builds run on the subscription, so nothing is billed

STAGES = ("building", "validating", "landing")  # the stages whose time a landed story reports
LINE_KEYS = ("test_added", "test_removed", "other_added", "other_removed")  # the changed lines a drain's landed row holds

STOP_KINDS = (  # (pattern in a stopped row's reason, the reason the heads down report counts it under); the first match wins
    (r"(?:Landing refused|waits in Backlog): ([a-z][a-z-]+)", r"landing refused: \1"),
    (r"^Close refused", "close refused"),
    (r"changed nothing in the worktree", "stuck, rounds changed nothing"),
    (r"failed validation the same way", "stuck, validation failed the same way"),
    (r"findings a second time|Held by the fresh reader", "held by the reader"),
    (r"reader failed", "reader failed"),
    (r"backstop", "spend backstop"),
    (r"usage limit", "usage limit"),
    (r"GitHub.*(?:hold|limit|points)", "GitHub limit"),
    (r"crashed or timed out", "builder crashed or timed out"),
    (r"no commit on the branch", "no commit"),
    (r"drain was stopped", "drain stopped by hand"),
)

CODE_KINDS = {"reader-held": "held by the reader", "idle": "stuck, rounds changed nothing", "policy-ask": "policy ask", "saved-work": "work saved",
              "crashed": "builder crashed or timed out", "usage-limit": "usage limit", "not-the-story": "not the story's failure", "close-refused": "close refused",
              "environment": "environment", "no-validation": "no validation"}  # a stopped row's logged reason; end-or-cap and refused-landing cover several causes, so STOP_KINDS reads their text


def epoch(value) -> float:
    """A run-log row's time in epoch seconds, or 0 for a row that has none (older rows carry no time)."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def minutes(seconds: float) -> str:
    """SECONDS as whole minutes in words, never negative."""
    count = int(max(0, seconds) // 60)
    return "under a minute" if count == 0 else f"{count} minute{'' if count == 1 else 's'}"


def priced(rows: list[dict]) -> list[dict]:
    """The rows in ROWS that record a cost. A chat build's token rows hold none, so no cost figure counts them as free."""
    return [r for r in rows if r.get("cost_usd") is not None]


def row_cost(rows: list[dict]) -> float:
    return sum(float(r["cost_usd"]) for r in priced(rows) if "round" in r)


def row_tokens(rows: list[dict]) -> int:
    """The input, output, cache_read and cache_write tokens of the round rows in ROWS. A chat row that names no session is left out, since the stories one session
    built side by side each summed the same messages into such rows."""
    return sum(int(r.get(k) or 0) for r in rows if "round" in r and (intake.runner(r) == "drain" or r.get("session"))
               for k in usage_sessions.TOKENS)


def token_words(count: float) -> str:
    """COUNT as '1.2 million tokens' from a million up, else '310,000 tokens'."""
    count = round(count)
    return f"{count / 1_000_000:.1f} million tokens" if count >= 1_000_000 else f"{count:,} token{'' if count == 1 else 's'}"


def cost_words(dollars: float) -> str:
    """'$0.77 (API-price equivalent, not billed)'."""
    return f"${dollars:.2f} ({PRICE_NOTE})"


def spend_words(tokens: float, cost: float) -> str:
    """'310,000 tokens and $0.77 (API-price equivalent, not billed)', with only the part that was recorded, or '' when neither was."""
    dollars = cost_words(cost) if cost else ""
    return " and ".join(part for part in (token_words(tokens) if tokens else "", dollars) if part)


def stage_seconds(rows: list[dict]) -> dict:
    """The seconds each of STAGES took in one story's ROWS, summed when it ran more than once: a stage's time is the `seconds` of the stage row after it. A stage
    the rows never finished is left out."""
    stages, took = [r for r in rows if r.get("stage")], {}
    for before, row in zip(stages, stages[1:]):
        if before["stage"] in STAGES:
            took[before["stage"]] = took.get(before["stage"], 0) + int(row.get("seconds") or 0)
    return took


def text(value, limit: int | None = 160) -> str:
    """VALUE on one line, cut to LIMIT characters with an ellipsis. A LIMIT of None is no cut."""
    flat = " ".join(str(value or "").split())
    return flat if limit is None or len(flat) <= limit else flat[: limit - 3] + "..."


def usage_stories(tagged: list[tuple[str, dict]]) -> list[dict]:
    """One record for each landed row, from every kept row of its story since that story's landing before: so an attempt that stopped counts toward the sessions,
    the stage times and the first-time pass. `whole` is False when the kept rows start after the story was claimed. `size` is its latest claimed row's.
    `tokens` is None unless every session recorded its usage, and `cost` unless every session reported its cost. `costs` holds each session's cost,
    None where unknown, and `lines` the landed row's LINE_KEYS, or None when it holds none."""
    waiting, found = {}, []
    for repo, row in tagged:
        key = (repo, str(row.get("story", "")).removesuffix("-review"))
        waiting.setdefault(key, []).append(row)
        if row.get("stage") != "landed":
            continue
        mine = waiting.pop(key)
        stages = [r.get("stage") for r in mine]
        # a resumed row continues a session its earlier row already counts
        sessions = [str(r.get("story")).endswith("-review") for r in mine if "round" in r and "stage" not in r and not r.get("resumed")]
        calls, used, gaps = session_totals(mine)
        found.append({"repo": repo, "story": key[1], "at": epoch(row.get("at")),
                      "commit": row.get("commit"), "whole": "claimed" in stages,
                      "chat": any(intake.runner(r) != "drain" for r in mine), "build": sessions.count(False), "review": sessions.count(True),
                      "checked": "validating" in stages, "first": stages.count("claimed") == 1 and stages.count("validating") == 1 and "stopped" not in stages,
                      "stages": stage_seconds(mine), "size": next((r.get("size") for r in reversed(mine) if r.get("stage") == "claimed"), None),
                      "tokens": sum(used.values()) if used and not gaps else None,
                      "cost": sum(float(r["cost_usd"]) for r in calls) if calls and len(priced(calls)) == len(calls) else None,
                      "costs": [r.get("cost_usd") for r in calls] or [None],
                      "lines": {key: int(row[key]) for key in LINE_KEYS} if all(key in row for key in LINE_KEYS) else None})
    return found


def stop_kind(reason: str, code: str = "") -> str:
    """The short reason a stopped row is counted under: its logged code's CODE_KINDS entry, else its STOP_KINDS match (rows from before the code carry none), else the first clause of its first line."""
    if code in CODE_KINDS:
        return CODE_KINDS[code]
    for pattern, kind in STOP_KINDS:
        if found := re.search(pattern, reason):
            return found.expand(kind)
    first = re.sub(r"^Drain (?:blocked|stopped for the owner): ", "", (reason.strip().splitlines() or [""])[0])
    return text(re.split(r"[.:,] ", first)[0], 80) or "no reason recorded"


def usage_stops(tagged: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """The first stopped row of each attempt, since one stop can log a second row that repeats it. A claim, a landing or the run's end starts a new attempt."""
    stopped, found = set(), []
    for repo, row in tagged:
        key = (repo, str(row.get("story")))
        if row.get("stage") in ("claimed", "landed"):
            stopped.discard(key)
        elif row.get("stage") == "run-end":
            stopped = {k for k in stopped if k[0] != repo}
        elif row.get("stage") == "stopped" and key not in stopped:
            stopped.add(key)
            found.append((repo, row))
    return found


def count_words(names: list[str]) -> str:
    return ", ".join(f"{name} {names.count(name)}" for name in sorted(set(names), key=lambda n: (-names.count(n), n)))


def session_totals(rows: list[dict]) -> tuple[list[dict], dict | None, int]:
    """The session rows among ROWS, the sum of each token kind over those that recorded usage (None when none did) and how many did not. A row marked
    usage_unknown, or with no token that row_tokens counts, records none: its zeros are a gap."""
    sessions = [r for r in rows if "round" in r and "stage" not in r]
    counted = [r for r in sessions if not r.get("usage_unknown") and row_tokens([r])]
    total = {key: sum(int(r.get(key) or 0) for r in counted) for key in usage_sessions.TOKENS} if counted else None
    return sessions, total, len(sessions) - len(counted)


def line_figures(stories: list[dict]) -> list[str]:
    """Work minutes (the stage minutes) and reported cost per 100 changed lines, then the lines added and removed per story, over the STORIES whose landed row
    holds changed lines. A story claimed before the kept rows is left out too, since its minutes and cost are not whole."""
    sized = [s for s in stories if s["whole"] and s["lines"]]
    left = len(stories) - len(sized)
    out = f" Left out, with no changed lines recorded or claimed before the kept rows: {left}." if left else ""  # a count of none is not printed as 0
    total = {key: sum(s["lines"][key] for s in sized) for key in LINE_KEYS}
    changed = sum(total.values())
    if not changed:
        return [f"Per 100 changed lines: unknown, no changed line is counted.{out}", "Changed lines per story: unknown, no changed line is counted."]
    seconds = sum(sum(s["stages"].values()) for s in sized)
    cost = figure_sum([c for s in sized for c in s["costs"]], lambda dollars: dollar_words(100 * dollars / changed))
    mean = {key: f"{value / len(sized):.1f}" for key, value in total.items()}
    return [f"Per 100 changed lines: {100 * seconds / 60 / changed:.1f} work minutes. Reported cost ({PRICE_NOTE}): {cost}. Stories counted: {len(sized)}.{out}",
            f"Changed lines per story, the average: test files {mean['test_added']} added and {mean['test_removed']} removed, "
            f"other files {mean['other_added']} added and {mean['other_removed']} removed."]


def repo_figures(rows: list[dict], stories: list[dict], stops: list[dict], since: str = "") -> list[str]:
    """The run-log figures of one repo from its ROWS, the STORIES it landed and its STOPS inside a period or a commit. `since` is the first date covered when
    the rows start part way through, so a count of none is not read as zero for the whole period. A figure with nothing to count is unknown."""
    after = f" since {since}" if since else ""
    if not stories:
        lines = [f"Stories landed: none recorded{after}. Sessions per story, first-time passes and stage minutes: unknown."]
    else:
        run = [s for s in stories if s["whole"] and not s["chat"]]
        built, checked = [s for s in run if s["build"]], [s for s in run if s["checked"]]
        per = (f"{sum(s['build'] for s in built) / len(built):.1f} build and {sum(s['review'] for s in built) / len(built):.1f} review, over {len(built)}"
               if built else "unknown")
        first = f"{round(100 * sum(s['first'] for s in checked) / len(checked))}% of {len(checked)}" if checked else "unknown"
        left = len(stories) - len(run)
        medians = ", ".join(f"{stage} {statistics.median(t) / 60:.1f}" if (t := [s["stages"][stage] for s in run if stage in s["stages"]]) else f"{stage} unknown"
                            for stage in STAGES)
        lines = [f"Stories landed: {len(stories)}{after}." + (f" {left} built in a chat or claimed before the kept rows, left out of the next two lines." if left else ""),
                 f"Sessions per story: {per}. Passed first time: {first}.", f"Median minutes: {medians}."]
    sessions, total, gaps = session_totals(rows)
    side = total and total["input"] + total["cache_read"] + total["cache_write"]
    share = f"{round(100 * total['cache_read'] / side)}%" if side else "unknown"
    kinds = total and ", ".join(f"{key.replace('_', ' ')} {total[key]:,}" for key in usage_sessions.TOKENS) + f". Cache read share of input: {share}"
    lines.append((f"Tokens: {kinds}." if total else "Tokens: unknown, no session usage is recorded.")
                 + (f" Unknown for {gaps} of {len(sessions)} sessions." if gaps else ""))
    costs = priced(sessions)
    lines.append(f"Reported cost: {cost_words(row_cost(costs))}, from {len(costs)} of {len(sessions)} sessions."
                 if costs else "Reported cost: unknown, no session reports one.")
    named = [r for r in rows if r.get("model") and r.get("kind") in KINDS]  # one line per model
    models = {m: [r for r in named if r["model"] == m] for m in {r["model"] for r in named}}
    spent = {m: row_cost(calls) for m, calls in models.items()}
    for model in sorted(models, key=lambda name: (-spent[name], name)):
        calls, known = models[model], len(priced(models[model]))
        counts = ", ".join(f"{kind} {sum(r['kind'] == kind for r in calls)}" for kind in KINDS)
        dollars = f"cost {dollar_words(spent[model])} ({PRICE_NOTE})" if known else "cost unknown"
        unknown = f", unknown for {len(calls) - known} of {len(calls)} calls" if 0 < known < len(calls) else ""
        lines.append(f"Model {model}: {counts} calls, output {token_words(sum(int(r.get('output') or 0) for r in calls))}, {dollars}{unknown}.")
    lines += line_figures(stories)
    lines.append(f"Stops by reason: {count_words([stop_kind(str(r.get('reason') or ''), str(r.get('code') or '')) for r in stops]) or 'none recorded' + after}.")
    return lines


def day(at: float) -> str:
    return local_config.local_time(at, "%Y-%m-%d")


def minute(at: float) -> str:
    return local_config.local_time(at, "%Y-%m-%d %H:%M %Z")


PARTS = {"chats": "Chats with subagents", "builders": "Builders", "readers": "Readers", "overhead": "Drain overhead", "keep-awake": "Keep-awake"}

KINDS = {"build": "builders", "read": "readers", "overhead": "overhead"}  # a run-log row's `kind` -> its part


MEASURES = ("time", "tokens", "dollars")


def blank(parts=tuple(PARTS)) -> dict:
    """PARTS with no record yet. A measure lists its recorded values, with None for each record that is missing."""
    return {part: {measure: [] for measure in MEASURES} for part in parts}


def together(parts: list[dict]) -> dict:
    """The sum of PARTS as one part: a part with no record makes the sum partial."""
    return {measure: [value for part in parts for value in (part[measure] or [None])] for measure in MEASURES}


def folder_slugs(repos: list[dict], rows: list[dict]) -> dict[str, str]:
    """folder name -> slug, for each of REPOS' own folder, its origin's repo name and every folder a run-log row gives its slug."""
    found = {}
    for repo in repos:
        found.update(dict.fromkeys((repo["name"], repo["slug"].rsplit("/", 1)[-1]), repo["slug"]))
    slugs = {repo["slug"] for repo in repos}
    return {**found, **{str(r["repo"]): r["slug"] for r in rows if r.get("repo") and r.get("slug") in slugs}}


def window_split(windows: list[tuple[float, float]], repos: list[dict], rows: list[dict], record: dict | None = None) -> list[dict]:
    """The usage of each (start, end) window split by who spent it, for REPOS, each {slug, name}, from the kept run-log ROWS, the transcripts on this
    computer and a heads down run RECORD, with no model or network call. Each window gives {"repos": {slug: parts}, "total": parts, "chats": why chats are
    unknown, or ''}, with parts as blank makes them. Chats are every session the run log does not name as a drain's. A drain row that names no repo, and
    keep-awake, count in the total only. The record states keep-awake's held seconds, and its `held_tokens` and `held_cost_usd` when it has them."""
    folders = folder_slugs(repos, rows)

    def repo_of(cwd: str) -> str | None:
        for path in (Path(cwd), *Path(cwd).parents):
            name = path.name
            if path.parent.name in ("_worktrees", "_worktrees.noindex"):  # a story's worktree is its repo's folder name and the story number, a base worktree `-base-` and 8 characters
                name = re.sub(r"-(\d+|base-[a-z0-9_]{8})$", "", name)
            if name in folders:
                return folders[name]
        return None

    # shortcut: a call is logged when it ends, so one still running counts as a chat; note each session at its start when a window is read during a run.
    calls = [r for r in rows if "round" in r and "stage" not in r and intake.runner(r) == "drain"]
    logged = {r["session"] for r in calls if r.get("session")}
    since = min((epoch(r.get("at")) for r in calls if r.get("session") and epoch(r.get("at"))), default=None)
    first = min((epoch(r.get("at")) for r in rows if epoch(r.get("at"))), default=None)
    seen, transcripts, chat_first, failed = usage_sessions.split_in(windows, logged, repo_of)
    found = []
    for (start, end), read in zip(windows, seen):
        split = {repo["slug"]: blank() for repo in repos}
        unnamed = blank(tuple(KINDS.values()))
        mine = [r for r in calls if start <= epoch(r.get("at")) < end]
        timed = set()
        for row in mine if first is not None and end > first else []:
            slug = row.get("slug")
            if slug and slug not in split:
                continue
            parts, session = split[slug] if slug else unnamed, row.get("session")
            if row.get("kind") not in KINDS:  # a row from before kinds were logged could be any of the three
                for part, measure in ((p, m) for p in KINDS.values() for m in MEASURES):
                    parts[part][measure].append(None)
                continue
            part = parts[KINDS[row["kind"]]]
            if session not in timed:  # a resumed call shares its session's transcript, which is timed once
                part["time"].append(read["seconds"].get(session))
            timed |= {session} - {None}
            part["tokens"].append(None if row.get("usage_unknown") else row_tokens([row]) or None)
            part["dollars"].append(row.get("cost_usd"))
        if since is None or start < since:
            why = f"the run log records session ids only from {minute(since)}" if since else "the run log records no session id"
        elif any(not r.get("session") and row_tokens([r]) for r in mine):
            why = "a call in this window recorded tokens with no session id, so it cannot be told from a chat"
        else:
            why = ""
        if not why:
            for slug, chats in read["chats"].items():
                split[slug]["chats"] = chats
            for row in rows:  # a chat landing names its session, so a transcript that is gone is known to be missing
                slug = row.get("slug") or folders.get(str(row.get("repo")))
                if (intake.runner(row) != "drain" and row.get("session") and slug in split
                        and start <= epoch(row.get("at")) < end
                        and row["session"] not in transcripts):
                    for measure in MEASURES:
                        split[slug]["chats"][measure].append(None)
        gaps = [(parts, tuple(KINDS.values())) for parts in split.values()] if first is not None and start < first < end else []
        if not why and (failed or chat_first is None or start < chat_first):
            gaps += [(parts, ("chats",)) for parts in split.values()]
        for parts, names in gaps:  # the logs reach only part of this window, so what they hold is partial
            for part, measure in ((p, m) for p in names for m in MEASURES):
                if parts[part][measure]:
                    parts[part][measure].append(None)
        total = {part: together([parts[part] for parts in split.values()] + ([unnamed[part]] if part in unnamed and unnamed[part]["tokens"] else []))
                 for part in PARTS}
        record_in = record if record and record.get("ended") and start <= record["start"] and record["ended"] <= end else None
        total["keep-awake"] = blank()["keep-awake"]
        if record_in:
            wider = record_in["start"] - start > 60 or end - record_in["ended"] > 60  # another run's record could have been in the rest of the window
            for measure, key in zip(MEASURES, ("held_seconds", "held_tokens", "held_cost_usd")):
                total["keep-awake"][measure] = [record_in.get(key)] + ([None] if wider else [])
        found.append({"repos": split, "total": total, "chats": why})
    return found


def figure_sum(values: list, words) -> str:
    """The sum of the recorded VALUES in WORDS, marked partial when a record is missing, or 'unknown' when none is recorded."""
    known = [value for value in values if value is not None]
    return "unknown" if not known else words(sum(known)) + (" (partial)" if len(known) < len(values) else "")


def dollar_words(dollars: float) -> str:
    return "under $0.01" if 0 < dollars < 0.005 else f"${dollars:.2f}"


MIN_COMPARE = 5  # shortcut: five answered stories before a share prints, as fewer swing on one story, upgrade if the share proves noisy at this size
TREND_DAYS = 7  # shortcut: a week of Repairs lines before the week's share is set against the week before, upgrade if a month is wanted


def _share(fixed: list, clean: list) -> str:
    total = len(fixed) + len(clean)
    return f"{len(fixed)} of {total} ({round(100 * len(fixed) / total)}%)" if total else "none landed"


def rework_lines(fixed: list[dict], clean: list[dict], before: tuple[list[dict], list[dict]], measurable: bool) -> list[str]:
    """How often a window's landed stories needed a repair (FIXED, against CLEAN), the same for the week before (BEFORE), and what a story that stayed fixed cost.
    The comparison prints once MEASURABLE, which needs TREND_DAYS of Repairs lines."""
    if len(fixed) + len(clean) < MIN_COMPARE:
        return ["## Rework", f"Too little history to compare: fewer than {MIN_COMPARE} landed "
                "stories have an answer."]
    known = [s["cost"] for s in clean if s["cost"] is not None]
    cost = f"{cost_words(sum(known) / len(known))}, over {len(known)}" if known else "unknown"
    lines = ["## Rework", f"- Landed stories that needed a repair: {_share(fixed, clean)}"
             + (f", the week before: {_share(*before)}." if measurable else ".")]
    if not measurable:
        lines.append(f"- The trend is not measurable yet: fewer than {TREND_DAYS} days of Repairs lines.")
    return lines + [f"- Cost per story that did not: {cost}."]


def split_lines(parts: dict, why: str) -> list[str]:
    """One line for each of PARTS, then their sum, whose time leaves out keep-awake's. WHY says why chats are unknown, or is ''."""
    # held time is the run's own clock, which overlaps the sessions' working time, and it records no tokens or dollars, so the sum leaves it out
    lines, whole = [], together([part for key, part in parts.items() if key != "keep-awake"])
    for name, part in [*((PARTS[key], parts[key]) for key in PARTS), ("All parts", whole)]:
        if name == PARTS["keep-awake"]:
            lines.append(f"- {name}: time {figure_sum(part['time'], lambda seconds: minutes(seconds) if seconds else 'none held')}.")
            continue
        dollars = figure_sum(part["dollars"], dollar_words)
        if name == PARTS["chats"] and dollars != "unknown":
            dollars += f" estimated at the rates of {usage_sessions.RATES_DATE}"
        because = f" Chats are unknown because {why}." if why and name == PARTS["chats"] else ""
        lines.append(f"- {name}: time {figure_sum(part['time'], minutes)}, tokens {figure_sum(part['tokens'], token_words)}, dollars {dollars}.{because}")
    return lines


def speed_lines(record: dict, log: list[dict] | None, mine: dict, start: float, end: float) -> list[str]:
    partial = ", partial since a cost is unknown" if record.get("partial") else ""
    spent = "unknown" if record.get("partial") and not record.get("spent") else f"${record.get('spent', 0):.2f}{partial} ({PRICE_NOTE})"
    lines = [f"The run took {minutes(end - start)}."]
    if record.get("cap_reached"):
        lines.append(f"The run reached its spending cap of ${record['cap']:.2f}. Recorded spend: {spent}.")
    else:
        cap = f"a cap of ${record['cap']:.2f}" if record["cap"] else "no cap"
        lines.append(f"Recorded spend: {spent}, with {cap}.")
    if len(caps := record.get("caps", [])) > 1:  # each cap the owner set, and when
        history = ", then ".join(f"${c['cap']:.2f} from {minute(c['at'])}" for c in caps)
        lines.append(f"The spending cap was {history}.")
    if log is None:
        return lines + ["The split and the earlier period: unknown, because the run log could not be read."]
    before = start - (end - start)
    earliest = min((epoch(r.get("at")) for r in log if epoch(r.get("at"))), default=None)
    if earliest is None:
        unknown, since = "unknown, because no run log is kept.", ""
    elif start <= earliest:
        unknown, since = f"unknown. The run log starts on {day(earliest)}.", ""
    else:
        unknown, since = "", day(earliest) if earliest > before else ""
    periods = [("This run", int(start), end + 1, ""), (f"The same length of time before it, from {minute(before)}", before, int(start), unknown)]

    def figures(slugs: list[str], first: float, last: float, why: str) -> list[str]:
        if why:
            return [f"- Figures: {why}"]
        rows = [r for slug in slugs for r in mine[slug] if first <= epoch(r.get("at")) < last]
        if not rows:
            return ["- Figures: unknown, no row is recorded in this period."]
        tagged = [(slug, r) for slug in slugs for r in mine[slug]]
        stories = [s for s in usage_stories(tagged) if first <= s["at"] < last]
        stops = [r for _, r in usage_stops(tagged) if first <= epoch(r.get("at")) < last]
        return [f"- {line}" for line in repo_figures(rows, stories, stops, since if first == before else "")]

    splits = window_split([(first, last) for _, first, last, _ in periods], record["repos"], log, record)
    lines += [f"Each split's dollars are {PRICE_NOTE}: chats are estimated from their transcripts, and the other parts are the costs the CLI reported. "
              "Time adds up each session's own working time, so sessions side by side each count."]
    for heading, slugs in [*((r["slug"], [r["slug"]]) for r in record["repos"]), ("Total", list(mine))]:
        lines += ["", f"### {heading}"]
        for (name, first, last, why), split in zip(periods, splits):
            parts = split["total"] if heading == "Total" else split["repos"][heading]
            lines += [f"{name}:", *figures(slugs, first, last, why), *split_lines(parts, split["chats"])]
    return lines


def short_title(title: str) -> str:
    """The first five words of a story's title, which name it without its number."""
    return " ".join(title.split()[:5])
