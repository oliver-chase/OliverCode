"""The slowdown check bug intake reads: each comparison of the run log's figures and of each scheduled task's tokens per run, and the rises confirmed among them."""

from __future__ import annotations

import math
import statistics
from collections import Counter
from pathlib import Path

from lib import bug_speed, cmd_status, schedules, usage_sessions

RISE_NEW, RISE_BEFORE, RISE_NEEDED = 15, 30, 30  # the newest figures, the most compared before them and the fewest a comparison needs
RISE_RATIO, RISE_SCORE, RISE_POINTS = 1.25, 2, 15  # a rise's least ratio of medians and rank score, and a first-time fall's least points
RISE_STAGE_SECONDS, RISE_TEST_SECONDS = 60, 30  # the least a stage's and a test run's median must grow
RUN_NEW, RUN_NEEDED = 10, 20  # a scheduled task's newest runs, compared with up to RISE_BEFORE before them, and the fewest with recorded tokens
SIZES = ("XS", "S", "M", "L", "XL")


def _size_rank(size: str) -> int:
    return SIZES.index(size) if size in SIZES else len(SIZES)


def rank_score(new: list[float], before: list[float]) -> float:
    """The Mann-Whitney U normal approximation of NEW against BEFORE, with the tie correction and no continuity correction: positive when NEW ranks higher, and
    0 when every value ties."""
    ranks, below, ties = {}, 0, 0
    for value, count in sorted(Counter(new + before).items()):
        ranks[value] = below + (count + 1) / 2
        below += count
        ties += count ** 3 - count
    n, m, total = len(new), len(before), below
    variance = n * m / 12 * (total + 1 - ties / (total * (total - 1)))
    return (sum(ranks[v] for v in new) - n * (n + 1) / 2 - n * m / 2) / math.sqrt(variance) if variance > 0 else 0.0


def sides(points: list, newest: int = RISE_NEW) -> tuple[list, list]:
    """(the earlier figures, the newest) of POINTS, each (time, figure, story or session): the NEWEST ones and at most RISE_BEFORE before them."""
    points = sorted(points)
    return points[-newest - RISE_BEFORE:-newest], points[-newest:]


def middle(points: list, floor: float | None) -> float:
    """The figure POINTS are compared by: their median, or with no FLOOR the percent of them that passed first time."""
    values = [p[1] for p in points]
    return 100 * sum(values) / len(values) if floor is None else statistics.median(values)


def inside_mark(now: float, then: float, floor: float | None) -> bool:
    """True when the figure NOW is inside the mark a rise passes against THEN: under RISE_RATIO times it, or with no FLOOR under RISE_POINTS points below it."""
    return then - now < RISE_POINTS - 1e-9 if floor is None else now < RISE_RATIO * then or now <= then


def _rise(points: list, what: str, floor: float | None, words, newest: int, ran: str) -> tuple[float, str] | None:
    """(score, line) when the NEWEST of POINTS are confirmed worse than those before, else None. RAN says what the newest did at their times. With a FLOOR a
    higher figure is worse: its median must be RISE_RATIO times the earlier one and FLOOR above it, and WORDS says a median. With none the figures are first-time passes, 1 or 0,
    and their share must fall RISE_POINTS points."""
    before, new = sides(points, newest)
    newer, older = [p[1] for p in new], [p[1] for p in before]
    now, then = middle(new, floor), middle(before, floor)
    worse = not inside_mark(now, then, floor) and (floor is None or now - then >= floor)
    if floor is None:
        score = -rank_score(newer, older)
        said = (f"{what} fell: {words(now)} of the newest {newest} against {words(then)} of the {len(older)} before them, "
                f"{newer.count(0)} of the {newest} did not pass first time")
    else:
        score = rank_score(newer, older)
        said = (f"{what} rose: median {words(now)} for the newest {newest} against {words(then)} for the {len(older)} before them, "
                f"{sum(v > then for v in newer)} of the {newest} above the earlier median")
    if not worse or score < RISE_SCORE:
        return None
    first, last = (cmd_status.minute(at) for at in (new[0][0], new[-1][0]))
    return score, f"{said}. The {newest} {ran} from {first} to {last}."


def _minute_words(seconds: float) -> str:
    return f"{seconds / 60:.1f} minutes"


def figure_series(rows: list[dict]) -> list[dict]:
    """Every comparison the kept run-log ROWS hold, those of each repo and size first, then each repo's clean test runs. Each is {"repo", "size" ('' for test
    runs), "what", "floor" (None for first-time passes), "words" (a figure in words), "points": [(landing time, figure, story)], "newest" (how many of them are
    compared with those before) and "needed" (the fewest a comparison takes)}."""
    rows = [r for r in rows if cmd_status.epoch(r.get("at"))]
    tagged = cmd_status.tag_repos(rows)
    stories = [s for s in cmd_status.usage_stories(tagged) if s["whole"] and not s["chat"]]
    found = []

    def add(repo: str, size: str, what: str, floor: float | None, words, points: list) -> None:
        found.append({"repo": repo, "size": size, "what": what, "floor": floor, "words": words, "points": points, "newest": RISE_NEW, "needed": RISE_NEEDED})

    for repo, size in sorted({(s["repo"], s["size"]) for s in stories if s["size"]}, key=lambda k: (k[0], _size_rank(k[1]))):
        mine = [s for s in stories if s["repo"] == repo and s["size"] == size]
        for stage in cmd_status.STAGES:
            add(repo, size, f"{stage} minutes", RISE_STAGE_SECONDS, _minute_words,
                [(s["at"], s["stages"][stage], s["story"]) for s in mine if stage in s["stages"]])
        add(repo, size, "tokens per story", 0, cmd_status.token_words, [(s["at"], s["tokens"], s["story"]) for s in mine if s["tokens"] is not None])
        add(repo, size, "first-time passes", None, lambda v: f"{round(v)}%", [(s["at"], int(s["first"]), s["story"]) for s in mine if s["checked"]])
    slugs = {str(r["slug"]).rsplit("/", 1)[-1]: str(r["slug"]) for r in rows if r.get("slug")}
    for repo in sorted({s["repo"] for s in stories}):
        folders = sorted({str(r["repo"]) for heading, r in tagged if heading == repo and r.get("repo")})
        add(repo, "", "test run", RISE_TEST_SECONDS, lambda v: f"{v:g} seconds",
            [(cmd_status.epoch(at), seconds, story) for folder in folders
             for seconds, at, story in bug_speed.counted_validations(rows, folder, slugs.get(repo, ""), timed=True)])
    return found


def series_rise(series: dict) -> tuple[float, str] | None:
    """(score, line) when one comparison of figure_series or task_series is a confirmed rise, else None."""
    points, task = series["points"], series.get("task")
    if len(points) < series["needed"] or not (rise := _rise(points, series["what"], series["floor"], series["words"], series["newest"],
                                                            "ran" if task else "landed")):
        return None
    where = f"scheduled task {task}" if task else f"{series['repo']}, {series['size']} stories" if series["size"] else series["repo"]
    return rise[0], f"{where}, {rise[1]}"


def confirmed(series: list[dict]) -> list[tuple[str, dict]]:
    """(line, comparison) for each of SERIES that is a confirmed rise, highest score first."""
    found = [(rise, one) for one in series if (rise := series_rise(one))]
    return [(rise[1], one) for rise, one in sorted(found, key=lambda f: -f[0][0])]


def _run_usage(session: str, projects: Path | None, seen: set) -> tuple[int, list[str]]:
    """(tokens, models) of one session's transcript and its subagents' transcripts, each message id in SEEN counted once, or (0, []) when the session's own
    transcript records none: it is gone, cannot be read or holds no usage."""
    path = usage_sessions.transcript(session, projects)
    if not path:
        return 0, []
    # shortcut: a subagent transcript that cannot be read adds nothing, so its run reads low; have usage_between say it failed if one is seen.
    found = [usage_sessions.usage_between(p, 0, math.inf, seen=seen) for p in [path, *sorted(path.with_suffix("").glob("subagents/**/*.jsonl"))]]
    totals = [sum(used[key] for key in usage_sessions.TOKENS) for used in found]
    return (sum(totals), sorted({used["model"] for used in found if used["model"]})) if totals[0] else (0, [])


def task_series() -> list[dict] | None:
    """The comparison of each scheduled task's tokens per run, shaped as figure_series gives them, with "task" (its id) and "models" (each session's), over its
    newest finished runs that the desktop app records. A run with no recorded tokens is left out. None when this computer has no scheduled task records."""
    runs = schedules.task_runs()
    if not runs:
        return None
    found = []
    for task, held in sorted(runs.items()):
        if schedules.deleted(task):
            continue
        seen, points, models = set(), [], {}
        for run in held[-RUN_NEW - RISE_BEFORE:]:  # oldest first, so a message a resumed session copied counts in the run that made it
            used, names = _run_usage(run.session, None, seen)
            if used:
                points.append((run.at / 1000, used, run.session))  # the app records milliseconds
                models[run.session] = names
        found.append({"task": task, "repo": "", "size": "", "what": "tokens per run", "floor": 0, "words": cmd_status.token_words, "points": points, "models": models,
                      "newest": RUN_NEW, "needed": RUN_NEEDED})
    return found
