"""The slowdown check bug intake reads: each comparison of the run log's figures and of each scheduled task's tokens per run, and the rises confirmed among them."""

from __future__ import annotations

import datetime
import math
import statistics
import time
from collections import Counter
from pathlib import Path

from lib import agent_loop, cmd_owner, cmd_status, failure_log, gitfiles, schedules, smoke_runner, usage_sessions
from lib.intake import landing
from lib.local_config import OC_ROOT, claude_dir, local_time

RISE_NEW, RISE_BEFORE, RISE_NEEDED = 15, 30, 30  # the newest figures, the most compared before them and the fewest a comparison needs
RISE_RATIO, RISE_SCORE, RISE_POINTS = 1.25, 2, 15  # a rise's least ratio of medians and rank score, and a first-time fall's least points
RISE_STAGE_SECONDS, RISE_TEST_SECONDS = 60, 30  # the least a stage's and a test run's median must grow
RUN_NEW, RUN_NEEDED = 10, 20  # a scheduled task's newest runs, compared with up to RISE_BEFORE before them, and the fewest with recorded tokens
SLOWEST_MODULES = 5  # the saved test modules the reader of a test run rise are given
VALIDATION_BUDGET = 300  # seconds, the longest cmd_land lets one validation take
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
             for seconds, at, story in counted_validations(rows, folder, slugs.get(repo, ""), timed=True)])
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


def counted_validations(rows: list[dict], name: str, slug: str, timed: bool = False) -> list:
    """The seconds of each drain validation the run log counts for repo NAME (slug owner/name), oldest first. A story's validating row runs to its
    queued row, or its landing row where none was logged, whose `seconds` is that validation. A
    reader
    of the story, or a landing of another story of the repo, between the two leaves it out.
    A chat build's rows carry a runner and are never counted. With `timed`, each is (seconds, the landing row's time, the story)."""
    waiting: dict[str, bool] = {}  # story -> True once a reader or another landing sits between its validating row and now
    counted = []
    for row in rows:
        if "runner" in row:
            continue
        story = str(row.get("story") or "")
        if row.get("repo") == name:
            if row.get("stage") == "validating":
                waiting[story] = False
            elif row.get("stage") in ("queued", "landing"):
                if story in waiting and not waiting.pop(story):
                    seconds = int(row.get("seconds") or 0)
                    counted.append((seconds, row.get("at"), story) if timed else seconds)
                for other in waiting if row.get("stage") == "landing" else ():
                    waiting[other] = True
        elif story.endswith("-review") or "review" in row:  # a reader's cost row or its verdict, matched by story and slug
            base = story.removesuffix("-review")
            if base in waiting and row.get("slug", slug) == slug:
                waiting[base] = True
    return counted


def slowest_modules(root: Path) -> list[str]:
    """Up to SLOWEST_MODULES of the test runner's saved timings of ROOT, slowest first, each as "name at 1.0s"."""
    ranked = sorted(smoke_runner.load_timings(root).items(), key=lambda item: -item[1])[:SLOWEST_MODULES]
    return [f"{module} at {seconds:.1f}s" for module, seconds in ranked]


def repo_rows(rows: list[dict], slug: str) -> list[dict]:
    """The ROWS of repo SLUG (owner/name), whatever folder wrote them: each that names it, each with no slug from a folder another row gives it, and each that
    names neither, such as a reader's verdict."""
    folders = {str(r["repo"]): str(r["slug"]) for r in rows if r.get("slug") and r.get("repo")}
    return [r for r in rows if not (r.get("slug") or r.get("repo")) or str(r.get("slug") or folders.get(str(r.get("repo")), "")).lower() == slug.lower()]


def rise_candidates(series: list[dict], rows: tuple | list = ()) -> list[dict]:
    """A candidate for each of SERIES that is a confirmed rise, highest score first, each with the run-log ROWS its reader is given."""
    return [{"sig": one["sig"], "series": one, "rows": list(rows), "branch": "", "at": max(one["points"])[0], "text": line}
                    for line, one in confirmed(series)]


def slowdowns(slug: str) -> tuple[list[dict], list[dict]]:
    """(the series, their rise_candidates) of every comparison of repo SLUG over the kept run log, each with its signature. A kept log that cannot be read raises OSError or
    ValueError."""
    rows = repo_rows(cmd_status.kept_rows(), slug)
    series = figure_series(rows)
    for one in series:
        one["sig"] = ":".join(filter(None, ("slowdown", slug.lower(), one["size"], one["what"])))
    return series, rise_candidates(series, rows)


def task_slowdowns() -> tuple[list[dict], list[dict]]:
    """(the series, their rise_candidates) of every scheduled task's comparison. A signature names the task and the measure and no repo, so each repo's bug intake shares it.
    Records that cannot be read raise OSError or ValueError."""
    series = task_series() or []
    for one in series:
        one["sig"] = f"slowdown:task:{one['task']}:{one['what']}"
    return series, rise_candidates(series)


def close_recovered(seen: dict, series: list[dict]) -> None:
    """Close the owner line of each read rise whose newest figures are back inside the mark against the earlier figure kept at its reading, and mark it
    recovered, so a later rise is read again."""
    for one in series:
        entry = seen.get(one["sig"])
        if not entry or entry.get("recovered") or len(one["points"]) < one["newest"]:
            continue
        now = middle(sides(one["points"], one["newest"])[1], one["floor"])
        if not inside_mark(now, entry["then"], one["floor"]):
            continue
        for item in cmd_owner.open_items():
            if item.get("key") == one["sig"]:
                cmd_owner.close(item["id"], f"Recovered: the newest {one['newest']} are at {one['words'](now)} against {one['words'](entry['then'])} at the first reading.")
        entry["recovered"] = failure_log.stamp()


def landed_commits(root: Path, ref: str, since: float) -> list[tuple[str, float, str]] | None:
    """(subject, commit time, 'sha subject: changed-line counts') of each commit on REF made from SINCE on, newest first, or None when git cannot read them."""
    ran = gitfiles.run(root, "log", ref, f"--since={datetime.datetime.fromtimestamp(since, datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                       "--format=%x00%ct%x09%h%x09%s", "--shortstat", timeout=60)
    if ran.returncode:
        return None
    found = []
    for block in ran.stdout.split("\0")[1:]:
        head, _, stat = block.partition("\n")
        at, sha, subject = head.split("\t", 2)
        found.append((subject, float(at), f"{sha} {subject}: {stat.strip() or 'no line changed'}"))
    return found


def scheduled_task(rise: dict) -> str | None:
    """What the reader of one scheduled task's rise gets: the figures, both sets of runs with their tokens and models, and the task's SKILL.md text.
    None when that file cannot be read."""
    series = rise["series"]
    try:
        instructions = (claude_dir() / "scheduled-tasks" / series["task"] / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    before, new = sides(series["points"], series["newest"])
    parts = [f"The slowdown:\n{rise['text']}"]
    for title, side in ((f"{len(before)} earlier runs", before), (f"{len(new)} recent runs", new)):
        parts.append(f"The {title}, oldest first:\n" + "\n".join(
            f"- {local_time(at, '%Y-%m-%d %H:%M %Z')}, {series['words'](used)}. Models: {', '.join(series['models'][session]) or 'not recorded'}."
            for at, used, session in side))
    return "\n\n".join(parts + [f"The task's instructions, from its SKILL.md:\n{instructions}"])


def slowdown_task(root: Path, rise: dict) -> str | None:
    """What the reader of one slowdown gets: the figures, both sets of stories with their landed commits, changed-line counts, models, stop reasons and
    the OliverCode commits their rows name, and for a test run rise every commit landed across both sets of runs and the slowest saved test modules. The reader
    runs no git command, so git is read here. None when it cannot be."""
    series = rise["series"]
    before, new = sides(series["points"], series["newest"])
    mine: dict[str, list[dict]] = {}
    for row in rise["rows"]:
        mine.setdefault(str(row.get("story", "")).removesuffix("-review"), []).append(row)
    rows = [r for p in before + new for r in mine.get(p[2], [])]
    start = min([p[0] for p in before + new]
                + [at for r in rows if (at := cmd_status.epoch(r.get("at")))])
    _, ref, note = landing(root)
    commits = landed_commits(root, ref, start - 3600) if ref else None
    if commits is None:
        return None

    def story(point) -> str:
        at_rows, number = mine.get(point[2], []), point[2].rsplit("-", 1)[-1]
        sessions = [r for r in at_rows if "round" in r and "stage" not in r]
        used = sorted({str(r["model"]) for r in sessions if r.get("model")})
        stops = [str(r["stop"]) for r in sessions if r.get("stop") and r["stop"] not in cmd_status.CLEAN_STOPS]
        stops += [cmd_status.text(r.get("reason")) for r in at_rows if r.get("stage") == "stopped"]
        engine = sorted({str(r["commit"])[:12] for r in at_rows if r.get("commit")})
        figure = series["words"](point[1]) if series["floor"] is not None else "passed first time" if point[1] else "did not pass first time"
        own = [f"  landed {line}" for subject, _, line in commits if f"(#{number})" in subject]
        return "\n".join([f"- story #{number}, {figure}. Models: {', '.join(used) or 'not recorded'}. Stop reasons: {'; '.join(stops) or 'none'}. "
                          f"OliverCode commits: {', '.join(engine) or 'not recorded'}.", *(own or ["  no landed commit names it"])])

    parts = [f"The slowdown, in {root.name}:\n{rise['text']}"] + ([note] if note else [])
    parts += [f"The {title}, oldest first:\n" + "\n".join(story(p) for p in side)
              for title, side in ((f"{len(before)} earlier stories", before), (f"{len(new)} recent stories", new))]
    if not series["size"]:
        across = [f"- {line}" for _, at, line in commits if before[0][0] - 3600 <= at <= new[-1][0] + 3600]
        parts.append("Every commit landed across both sets of runs:\n" + ("\n".join(across) or "none"))
        parts.append("The slowest test modules the test runner saved: " + (", ".join(slowest_modules(root)) or "not recorded"))
    shas = sorted({str(r["commit"]) for r in rows if r.get("commit")})
    if shas and (named := gitfiles.out(OC_ROOT, "log", "--no-walk", "--ignore-missing", "--format=%h %s", *shas).strip()):
        parts.append(f"The OliverCode commits named above:\n{named}")
    return "\n\n".join(parts)


def queue_slowdown(slug: str, series: dict, then: float, now: float, outcome: str) -> None:
    """One owner line for a slowdown, marked as one and naming no `story`, so a chat never says a drain handed it back. The caller passes the reader's own
    words through cmd_status.safe. A scheduled task's line names the task in place of the repo."""
    where = f"{series['size']} stories, " if series["size"] else ""
    subject = f"scheduled task {series['task']}" if "task" in series else slug
    step = f"Slowdown in {subject}, {where}{series['what']}: {series['words'](then)} before, {series['words'](now)} now. {outcome}"
    cmd_owner.add("bug-intake", step, extra={"slowdown": True}, key=series["sig"])


def _since(seconds: float) -> str:
    """The run log stamp `seconds` before now."""
    then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    return then.strftime("%Y-%m-%dT%H:%M:%SZ")


def run_pace(landed: int, began: float, slug: str) -> dict:
    """The landings per hour of the run of `slug` that began at `began`, and the median seconds and test
    processes of its repo's full test runs (at least half the most tests any of them ran). A figure with
    no run is left out, and {} when the run log cannot be read."""
    seconds = max(time.time() - began, 60)
    try:
        start = _since(seconds)
        runs = [r for r in agent_loop.run_log_rows() if r.get("check") == "validation"
                and r.get("at", "") >= start and r.get("exit") == 0 and r.get("tests")
                and str(r.get("slug", "")).lower() == slug.lower()]
    except Exception:  # noqa: BLE001 -- a figure never hides the run's end
        return {}
    pace: dict = {"perHour": round(landed * 3600 / seconds, 1)}
    full = [r for r in runs if r["tests"] * 2 >= max(x["tests"] for x in runs)]
    for key, field in (("smokeSeconds", "seconds"), ("processes", "processes")):
        if values := [r[field] for r in full if r.get(field)]:
            pace[key] = statistics.median(values)
    return pace


def pace_said(pace: dict) -> str:
    """The closing line's pace figures, or "" when the run measured no test seconds."""
    if "smokeSeconds" not in pace:
        return ""
    return (f" Pace: {pace['perHour']:g} landings per hour, tests {pace['smokeSeconds']:g}s on "
            f"{pace.get('processes', 0):g} processes.")
