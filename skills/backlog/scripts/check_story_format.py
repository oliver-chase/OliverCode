#!/usr/bin/env python3
"""Check that an issue body follows references/story-template.md.

Usage: check_story_format.py [BODY_FILE|-] [--title TITLE] [--offline] [--new] [--config CONFIG]
Reads the body from BODY_FILE, or from stdin when the file is omitted or "-". Prints each
missing part with its fix and exits 1 when any part is missing, 0 when the body is complete,
2 on a usage error. A story also lists each open story whose Files area shares a file or folder
with it, read once through gh; `--offline` skips that read. `--new` is for a body being filed
for the first time and requires a story's Repeatable, Left out and Home lines and its build order behind an open redesign stage, and that its named checks run and state a fixed value. `--config` names the repo the story
changes, which is the current directory's without it. With `--new`, a Story also needs a `Change: edit|repair|new PATH` line for each
change and a `Tests: none|add|change|new ...` line. A body with a Creates line, a size of M or more, an epic work type, or a
recent repair also needs a `Discovery:` brief with a Measure, Options considered and, for a new file, Existing candidates.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from lib import cli  # noqa: E402

cli.use_newer_python(sys.argv, required=True)  # before the imports below, which fail on an old Python
# the origin slug and the open-stories read
from lib import backlog_setup, intake, policy  # noqa: E402
from lib import agent_loop, gitfiles, repo_name_guard  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "hooks"))
from pretool_guard import suite_run  # noqa: E402

STORY_SENTENCE = re.compile(r"\bAs (?:the|an?)\s+[^,\n]+?,?\s+I want\s+.+?,\s*so that\s+\S", re.I | re.S)
EPIC_LINE = re.compile(r"^\s*Epic:\s*(?:[\w.-]+/[\w.-]+)?#\d+\s*$", re.M)
BLOCKER_VALUE = re.compile(r"(?:none\b|(?:[\w.-]+/[\w.-]+)?#\d+)", re.I)  # what a Blocked by line must start with
FENCE = re.compile(r"^\s*```.*?^\s*```", re.M | re.S)
FILE_EXT = r"py|sh|md|js|ts|tsx|jsx|json|ya?ml|go|rb|rs|java|c|h|cpp|txt"  # extensions a file citation may carry
LINE_NUMBER = re.compile(rf"\blines? \d+\b|[\w/.-]+\.(?:{FILE_EXT}):\d+\b", re.I)
PRIORITY = re.compile(r"\bPriority:\s*(\S+?)[.,;\s]", re.I)
SIZE = re.compile(r"\bSize:\s*(\S+?)[.,;\s]", re.I)
WORK_TYPE = re.compile(r"\bWork type:\s*(\w+)", re.I)
PLACEHOLDER = re.compile(r"<[A-Za-z][A-Za-z /|-]*>")
COVERAGE_LINE = re.compile(r"^\s*(?:[-*]\s*)?Existing coverage checked:\s*\S", re.I | re.M)
STEP = re.compile(r"^\s*(Given|When|Then|And|But)\b", re.I)
COVERAGE_TEXT = re.compile(r"^\s*(?:[-*]\s*)?Existing coverage checked:(.*)$", re.I | re.M)
AREA = intake.AREA  # one reader of the Files area line, shared with the filing check and the land gate
FIELDS_LINE = r"^(?=(?:Priority|Size|Work type):)"  # a story's own fields start their line
FIT_LINE = re.compile(r"^[ \t*-]*Fit:[ \t*]*\S", re.I | re.M)
FIT_TEXT = re.compile(r"^[ \t*-]*Fit:(.*?)(?=\n\s*\n|\Z)", re.I | re.M | re.S)  # the Fit answer up to its blank line
EXTENDS = re.compile(r"\b(?:extends?|extending|extended|reuses?|reusing|reused)\b(?!\s+(?:nothing|no)\b)", re.I)  # a Fit answer that builds on code
FIT_REASON = re.compile(r"\bno\b[^\n.]*\bfits?\b", re.I)  # with a Creates line, why no existing file fits
# shortcut: verb list, so a replacing Fit line in other words passes; "replaces nothing" is none. Add a word when one is filed.
REPLACES = re.compile(r"\b(?:replac(?:es|ing|ed|e)|rework(?:s|ing|ed)?)\b(?!\s+(?:nothing|no)\b)", re.I)
DELETES_LINE = re.compile(r"^[ \t*-]*Deletes:[ \t*]*(?!(?:none|nothing|n/a|tbd)[ \t.*]*$)\w[^\n]*\w", re.I | re.M)  # what goes, or nothing and why
REPEATABLE_LINE = re.compile(r"^[ \t*-]*Repeatable:[ \t*]*(?:yes|no)\b[^\w\n]*\w", re.I | re.M)  # an answer and its reason
LEFT_OUT_LINE = re.compile(r"^[ \t*-]*Left out:[ \t*]*(?!(?:none|nothing|n/a|tbd)[ \t.*]*$)\w[^\n]*\w", re.I | re.M)  # what a larger version adds, not a bare none
SECOND_OPINION = re.compile(r"\bsecond[- ]opinion[\s:,]+(?:(?:dis)?agreed|differed|skipped)\b", re.I)
UNSPLITTABLE_LINE = re.compile(r"^[ \t*-]*Unsplittable:[ \t*]*\S[^\n]*\w", re.I | re.M)  # why one builder must hold it whole
STAGE_SIZES = ("L", "XL")
SCENARIO_LINE = re.compile(r"^\s*(?:Scenario(?: Outline)?:|Given\b|When\b|Then\b|And\b|But\b).*$", re.M)
QUOTED = re.compile(r'"[^"\n]*"|`[^`\n]*`')
LINE_TARGET = re.compile(r"\b(?:under|below|within|(?:fewer|less|no more) than|at most|(?:in|to) (?:about|around|roughly))\s+"
                         r"(?:(?:about|around|roughly)\s+)?~?\d[\d,]*\s+lines?\b|\b\d[\d,]*\s+lines?\s+or\s+(?:fewer|less)\b", re.I)

HOME_LINE = re.compile(r"^[ \t*-]*Home:(.*)$", re.I | re.M)
NEW_JOB = re.compile(r"\bnew job\b[^\n]*\bbecause\s+\S", re.I)
BUILDS_FIRST = re.compile(r"^[ \t*-]*Builds first:[ \t*]*\S[^\n]*\w", re.I | re.M)
EPIC_NUMBER = re.compile(r"^\s*Epic:\s*#(\d+)\s*$", re.M)

PRIORITIES = ("P0", "P1", "P2")
SIZES = ("XS", "S", "M", "L", "XL")
WORK_TYPES = ("Story", "Epic")

TEMPLATE = "references/story-template.md"


def gherkin_problems(body):
    """Return problems with the Feature and Scenario blocks, each as (part, fix)."""
    lines = body.splitlines()
    if not any(re.match(r"^\s*Feature:\s*\S", l) for l in lines):
        return [("Gherkin Feature", "add a `Feature: <name>` line inside a ```gherkin fence, as in " + TEMPLATE)]
    scenarios, current = [], None
    for line in lines:
        m = re.match(r"^\s*Scenario(?: Outline)?:\s*(.*)$", line)
        if m:
            current = {"name": m.group(1).strip() or "(unnamed)", "steps": []}
            scenarios.append(current)
            continue
        s = STEP.match(line)
        if s and current is not None:
            current["steps"].append(s.group(1).title())
    if not scenarios:
        return [("Gherkin Scenario", "add at least one `Scenario: <name>` with Given, When and Then lines")]
    problems = []
    for sc in scenarios:
        kinds = [k for k in sc["steps"] if k in ("Given", "When", "Then")]
        missing = [k for k in ("Given", "When", "Then") if k not in kinds]
        if missing:
            problems.append((f"Scenario \"{sc['name']}\" lacks {', '.join(missing)}",
                             f"give every scenario a Given, a When and a Then line"))
        elif kinds.index("Given") > kinds.index("When") or kinds.index("When") > kinds.index("Then"):
            problems.append((f"Scenario \"{sc['name']}\" steps are out of order",
                             "write the steps in the order Given, When, Then"))
    return problems


def field(pattern, body):
    """The pattern's match on a fields line, else its first one, since a scenario may quote another story's fields."""
    return re.search(FIELDS_LINE + ".*?" + pattern.pattern, body, re.M | re.I) or pattern.search(body)


def size_field(body):
    """The Size field's match on BODY, as `field` reads it, shared by every reader of the declared size."""
    return field(SIZE, body + " ")


def work_type_field(body):
    """The Work type field's match on BODY, as `field` reads it, shared by every reader of the declared work type."""
    return field(WORK_TYPE, body)


def kind_of(body, kind=None):
    """The kind a body is checked as: the one asked for, else its Work type line, else a story."""
    wt = work_type_field(body)
    return (kind or (wt.group(1) if wt else "Story")).capitalize()


def files_of(body):
    """The entries on the Files area line, read as intake reads them."""
    area = AREA.search(body)
    return intake._tokens(area.group(1)) if area else []


def open_stories(root, slug=None):
    """{number: {"title", "body"}} of the open issues of `slug` (OWNER/NAME), else of the repo whose origin remote is at `root`, read through
    intake.open_stories. Raises RuntimeError when there is no origin remote or GitHub cannot read them."""
    origin = (slug,) if slug else backlog_setup.origin_owner_name(Path(root or "."))
    if origin is None:
        raise RuntimeError("this checkout has no origin remote to name the repo")
    return intake.open_stories("/".join(origin))


def overlap_problems(body, stories):
    """(part, fix) for each open story in `stories` ({number: {"title", "body"}}) that intake.related_to relates to the body.
    The body passes an overlap only when its Existing coverage checked line names that story's number."""
    coverage = COVERAGE_TEXT.search(body)
    named = set(re.findall(r"#(\d+)", coverage.group(1))) if coverage else set()
    problems = []
    for number in intake.related_to(body, stories):
        if str(number) in named:
            continue
        story = stories[number]
        problems.append((f"Open story #{number} \"{story.get('title') or ''}\" touches the same files",
                         f"add the new scenarios to #{number}, or name #{number} in `Existing coverage checked:` and say why this work is separate"))
    return problems


def do_problems(body):
    """(part, fix) for a line-count target in a scenario."""
    target = LINE_TARGET.search(QUOTED.sub("", "\n".join(SCENARIO_LINE.findall(body))))
    return [(f"Line target \"{target.group(0)}\" in a scenario",
             "state the behavior to keep, with no line target")] if target else []


def map_jobs(root):
    """{job: {places}} of the repo's docs/SYSTEM-MAP.md, or {} when it has none."""
    try:
        text = (Path(root) / "docs" / "SYSTEM-MAP.md").read_text(encoding="utf-8")
    except (OSError, TypeError):
        return {}
    rows = [[c.strip() for c in line.split("|")[1:-1]] for line in text.splitlines() if line.startswith("| ")]
    return {r[0]: set(re.split(r"[,\s`]+", r[2])) for r in rows if len(r) >= 3 and r[0] not in ("Job", "---") and not r[0].startswith("-")}


def home_for(path, root):
    """The `Home:` line for a story whose rule lives in PATH: the map job that lists it, else a new job. "" when the repo has no map."""
    jobs = map_jobs(root)
    job = next((j for j, places in jobs.items() if path in places), None)
    if job:
        return f"Home: {job}, {path}."
    return f"Home: new job, because no job in docs/SYSTEM-MAP.md lists {path}." if jobs else ""


def home_problems(body, root):
    """(part, fix) when the repo has a system map and the body's `Home:` line neither names a map job with one of its files nor says why a new job is needed."""
    jobs = map_jobs(root)
    if not jobs:
        return []
    found = HOME_LINE.search(body)
    text = found.group(1) if found else ""
    words = {w.rstrip(".") for w in re.findall(r"[\w./-]+", text)}
    if NEW_JOB.search(text) or any(job.lower() in text.lower() and places & words for job, places in jobs.items()):
        return []
    return [("Home line", "add `Home: <job in docs/SYSTEM-MAP.md>, <the one file that owns the rule>`, or `Home: new job, because <why no job fits>`, as in " + TEMPLATE)]


def order_problems(body, stories):
    """(part, fix) for each open story that shares a file with the body and belongs to an open epic titled a redesign, unless the body is
    blocked by it or a `Builds first:` line says why building first adds no copy."""
    epics = {n for n, s in stories.items() if kind_of(s.get("body") or "") == "Epic" and re.search(r"redesign", s.get("title") or "", re.I)}
    blocked = {int(n) for v in intake.BLOCKED_BY.findall(body) for n in re.findall(r"#(\d+)", v)}
    if BUILDS_FIRST.search(body):
        return []
    problems = []
    for n in intake.related_to(body, stories):
        epic = EPIC_NUMBER.search(stories[n].get("body") or "")
        if epic and int(epic.group(1)) in epics and n not in blocked:
            problems.append((f"Open redesign stage #{n} \"{stories[n].get('title') or ''}\" touches the same files",
                             f"add `Blocked by: #{n}`, or `Builds first: <why building first adds no copy>`"))
    return problems


def named_code(body, answer):
    """True when the Fit answer names a path, or a backticked name, that the Files area or the coverage line also names."""
    names = re.findall(r"`([^`\n]+)`", answer) + re.findall(r"[\w.-]*[/.][\w./-]*\w", answer)
    where = " ".join(m.group(1) for m in (AREA.search(body), COVERAGE_TEXT.search(body)) if m)
    return any(n in where for n in names)


COUNT_CHECK = re.compile(r"^(?:git grep|grep)\b.*\s-c\b|^wc -l\b")  # a count check, which must state the value it prints
COUNT_VALUE = re.compile(r"\bprints \d+\b|\bfinds no match\b|\bfinds at least \d+\b", re.I)
COUNT_VAGUE = re.compile(r"\b(?:lower than|fewer than|more than|by the number)\b", re.I)  # a count with no fixed answer
LONG_ANALYSIS = re.compile(r"^[ \t*-]*(?:Change:|When\b|Then\b)[^\n]*\b(?:overlap\.py|cut_measure\.py --map)\b", re.I | re.M)  # a build cannot finish it
CHANGE_FILE = re.compile(r"^([ \t*-]*Change:[ \t]*(?:edit|repair|new)[ \t]+)\S+", re.I | re.M)  # the file a Change line edits, which may be overlap.py itself


def check_run_problems(body, root):
    """(part, fix) for each named check of a new story that does not run in `root`, exits 2 or more, or times out, with its output."""
    return [(f"Named check `{command}` does not run",
             f"fix the command so it runs in this repo: it printed {(output or f'exited {code}')[:300]}")
            for command, _, code, output in agent_loop.run_named_checks(root, agent_loop.named_checks(body))
            if code is None or code >= 2]


def count_value_problems(body):
    """(part, fix) for each `grep -c` or `wc -l` check on a Then or And line whose prose states no value it prints, or states a vague one."""
    problems = []
    for line in agent_loop.CHECK_LINE.findall(body):
        prose = agent_loop.NAMED_CHECK.sub("", line)
        if COUNT_VAGUE.search(prose) or not COUNT_VALUE.search(prose):
            problems += [(f"Count check `{command}` has no fixed answer",
                          "state the value it must print, such as \"prints 29\" or \"finds no match\", not a comparison")
                         for command in agent_loop.NAMED_CHECK.findall(line) if COUNT_CHECK.search(command)]
    return problems


def analysis_problems(body):
    """(part, fix) when a Change, When or Then line asks the builder to run a long analysis, not when a Change line edits the file named."""
    if not LONG_ANALYSIS.search(CHANGE_FILE.sub(r"\1", body)):
        return []
    return [("Long analysis in a Change, When or Then line",
             "the session runs overlap.py or cut_measure.py --map before filing: name its result in the story, not the command")]


SUITE_LINE = re.compile(r"^[ \t*-]*(?:(?:Given|When|Then|And|But)\b|Change:).*$", re.I | re.M)  # a step or Change line
RUN_ASK = re.compile(r"\b(?:run|runs|running|pass|passes|passing)\b", re.I)
WHOLE_SUITE_WORDS = re.compile(r"\b(?:full|whole|entire)\s+(?:test\s+)?suite\b", re.I)
BACKTICKED = re.compile(r"`([^`\n]+)`")


def suite_problems(body):
    """(part, fix) for each step or Change line that asks for the whole suite to run or pass: a backticked command runs_suite
    reads as one, or the words full or whole test suite. A Change line's edited file is no run, so `validate.sh` edited passes."""
    problems = []
    for line in SUITE_LINE.findall(CHANGE_FILE.sub(r"\1", body)):
        if not RUN_ASK.search(line):
            continue
        if WHOLE_SUITE_WORDS.search(line) or any(suite_run(command)[0] for command in BACKTICKED.findall(line)):
            problems.append((f"Whole-suite run in \"{line.strip()[:120]}\"",
                             "run the tests that cover the change with `python3 scripts/lib/smoke_runner.py . FILE...`, because the landing "
                             "runs the full suite once; as in " + TEMPLATE))
    return problems


DISCOVERY_LINE = re.compile(r"^[ \t*-]*Discovery:[ \t*]*\S", re.I | re.M)
DISCOVERY_TEXT = re.compile(r"^[ \t*-]*Discovery:(.*?)(?=\n\s*\n|\Z)", re.I | re.M | re.S)
READBACK_MEASURE = re.compile(r"^[ \t*-]*Measure:\s*(command|file)\s+`?(.*?)`?\s*>=\s*(-?\d+(?:\.\d+)?)\s+by\s+(\d{4}-\d{2}-\d{2})\s*$",
                              re.I | re.M)  # "Measure: command `CMD`|file PATH >= N by DATE", the form the daily readback reads (complete_story.measure_line)
MEASURE_LINE = re.compile(r"^[ \t*-]*Measure:[ \t*]*\S[^\n]*?\bfrom\b[^\n]*?\b\d+\s*days?\b[^\n]*?\btarget\b", re.I | re.M)
OPTIONS_LINE = re.compile(r"^[ \t*-]*Options considered:[ \t*]*\S", re.I | re.M)
CANDIDATES_LINE = re.compile(r"^[ \t*-]*Existing candidates:(.*)$", re.I | re.M)
OPEN_QUESTION_LINE = re.compile(r"^[ \t*-]*Open question:(.*)$", re.I | re.M)
SEARCHED_CUE = re.compile(r"\bsearched\b.*?(?:`[^`\n]+`|[\w.-]*[/.][\w./-]*\w|\d)", re.I)
RECOMMEND_CUE = re.compile(r"\brecommend(?:s|ed|ation)?\b", re.I)
CITED_FILE = re.compile(rf"[\w./-]+\.(?:{FILE_EXT})\b", re.I)


def discovery_required(body, root=None):
    """The trigger phrase when BODY needs a `Discovery:` brief: a Creates line, a size of M or more, an epic work type, or
    a repair of a function that recent_repairs finds repaired in the last REPAIR_DAYS days. "" when none apply."""
    if intake.creates(body):
        return "a Creates line"
    s = size_field(body)
    if s and s.group(1).upper() in ("M", "L", "XL"):
        return f"a size of {s.group(1).upper()}"
    wt = work_type_field(body)
    if wt and wt.group(1).capitalize() == "Epic":
        return "an epic work type"
    if root is not None:
        for verb, backticked_path, unquoted_path, name in CHANGE_LINE.findall(body):
            if verb.lower() == "repair" and name and recent_repairs(root, backticked_path or unquoted_path, name):
                return f"a repair of {name} in the last {REPAIR_DAYS} days"
    return ""


def cited_files_missing(text, root, creates):
    """The file names TEXT cites, backticked or bare, that resolve to no path under ROOT and sit on no CREATES list."""
    names = set(re.findall(r"`([^`\n]+)`", text)) | set(CITED_FILE.findall(text))
    return sorted(n for n in names if ("/" in n or CITED_FILE.fullmatch(n)) and n not in creates and not (Path(root) / n).exists())


def discovery_problems(body, root):
    """(part, fix) for a body's decision brief. `discovery_required` names the trigger that makes a `Discovery:` line required;
    once found, the brief needs `Measure`, `Options considered`, an `Existing candidates` line naming what was checked
    before a `Creates:` line adds a file, cited files that exist in the repo, and a searched, recommended answer on every
    `Open question` line. An epic's `Work type` line is itself a trigger, so its Measure line is required the same way."""
    trigger = discovery_required(body, root)
    if trigger and not DISCOVERY_LINE.search(body):
        return [("Discovery line", f"add `Discovery: <the brief: what you searched, the options considered and your "
                                    f"recommendation>`, because {trigger} needs the read, as in " + TEMPLATE)]
    if not trigger:
        return []
    problems = []
    if not (READBACK_MEASURE.search(body) or MEASURE_LINE.search(body)):
        problems.append(("Measure line", "add `Measure: command `CMD` >= N by YYYY-MM-DD` (read back daily) or `Measure: <metric>, from <source>, "
                                         "over <N> days, target <value>` (read by a person), as in " + TEMPLATE))
    if not OPTIONS_LINE.search(body):
        problems.append(("Options considered line", "add `Options considered: <the options weighed and why one was picked>`"))
    creates = set(intake.creates(body))
    candidates = CANDIDATES_LINE.search(body)
    if creates and not (candidates and candidates.group(1).strip()):
        problems.append(("Existing candidates line", "add `Existing candidates: <the files, functions or documents you checked>` "
                                                      "naming what was examined before adding a new file"))
    brief = DISCOVERY_TEXT.search(body)
    if root is not None and brief:
        for missing in cited_files_missing(brief.group(1), root, creates):
            problems.append((f"Discovery brief cites {missing} which is not in the repo",
                             "name a file that exists, or add a `Creates:` line for it"))
    for q in OPEN_QUESTION_LINE.findall(body):
        if not (SEARCHED_CUE.search(q) and RECOMMEND_CUE.search(q)):
            problems.append((f"Open question \"{q.strip()[:80]}\" has no search or recommendation",
                             "name the file or figure searched and the answer you recommend"))
    return problems


def check_body(body, kind=None, line_numbers=False, root=None, files=False, fit=False, new=False, home=False):
    """Return a list of (missing part, fix) for the body. An empty list means it is complete.

    A story always requires its Blocked by line. `line_numbers=True` flags a line number, set by the command and
    settle_stopped; the library default leaves it off so intake's scan and the generated bodies are judged as they were.
    `files=True` requires the Files area line of a story, which dispatch needs; the command sets it.
    `root` is the repo the story changes, so a Files area entry that is a folder there is named.
    `fit=True` requires a story's Fit line, a second-opinion result on its coverage line, and a `Deletes:` line when the Fit
    line says it replaces or reworks something; the command, bug intake and settle_stopped set it.
    `home=True` requires a story's Home line where the repo has a system map; the command's `--new`, bug intake and stage 0 set it.
    `new=True` requires a story's Repeatable and Left out lines, and a named check on one that changes a document; with `root`, each
    named check must run there, a count check must state its value, no Change, When or Then line may ask for a long analysis, and no
    step or Change line may ask for the whole suite to run or pass. It also
    requires a `Discovery:` brief, with a Measure and the rest `discovery_problems` names, on any body `discovery_required` marks, story
    or epic alike. Only the command's `--new` and the settle path set it, so a filed story is not judged.
    """
    problems = []
    wt = work_type_field(body)
    work_type = wt.group(1).capitalize() if wt else None
    kind = kind_of(body, kind)

    if not STORY_SENTENCE.search(body.replace("*", "")):
        problems.append(("User story sentence",
                         "start with `**As the <role>**, I want <the ask>, so that <the outcome>.`"))
    problems += gherkin_problems(body)
    if kind == "Story" and not EPIC_LINE.search(body):
        problems.append(("Epic link", "add a line `Epic: #<number>` naming the epic this story belongs to; "
                                      "pick or create one first"))
    if kind == "Story" and not any(BLOCKER_VALUE.match(v) for v in intake.BLOCKED_BY.findall(body)):
        problems.append(("Blocked by line", "add `Blocked by: none.` or `Blocked by: #<number>` naming the story "
                                            "that must land first, as in " + TEMPLATE))
    if kind == "Story" and not COVERAGE_LINE.search(body):
        problems.append(("Existing coverage checked line",
                         "add `Existing coverage checked:` naming the code, doc or issue you searched and what you found, as in " + TEMPLATE))
    if fit and kind == "Story":
        if not FIT_LINE.search(body):
            problems.append(("Fit line", "add `Fit:` answering the fit check, as in " + TEMPLATE))
        covered = COVERAGE_TEXT.search(body)
        if covered and not SECOND_OPINION.search(covered.group(1)):
            problems.append(("Second-opinion result", "add `second opinion agreed`, `differed` or `skipped` and why to the "
                                                      "`Existing coverage checked:` line, as in " + TEMPLATE))
        fit_text = FIT_TEXT.search(body)
        if fit_text and REPLACES.search(fit_text.group(1)) and not DELETES_LINE.search(body):
            problems.append(("Deletes line", "add `Deletes:` naming the old version this story removes, or `Deletes: nothing, because <why>`, "
                                             "as in " + TEMPLATE))
        if fit_text and intake.creates(body):
            if not FIT_REASON.search(fit_text.group(1)):
                problems.append(("Fit reason for a Creates line", "say in `Fit:` why no existing file fits, as in " + TEMPLATE))
        elif fit_text and EXTENDS.search(fit_text.group(1)) and not named_code(body, fit_text.group(1)):
            problems.append(("Fit names no code", "name the file or function extended in `Fit:`, which the Files area or coverage line also names, "
                                                  "or add a `Creates:` line and say why no home fits, as in " + TEMPLATE))
    if home and kind == "Story":
        problems += home_problems(body, root)
    if new and kind == "Story" and not REPEATABLE_LINE.search(body):
        problems.append(("Repeatable line", "add `Repeatable: yes, <how it applies again>` or `Repeatable: no, <why it is one time>`, "
                                            "as in " + TEMPLATE))
    if new and kind == "Story" and not LEFT_OUT_LINE.search(body):
        problems.append(("Left out line", "add `Left out: <what a larger version would add>, because <why it is left out>`, "
                                          "as in " + TEMPLATE))
    if new and kind == "Story" and any(f.endswith((".md", ".rst", ".txt")) or f.startswith("docs/") for f in files_of(body)) and not agent_loop.named_checks(body):
        problems.append(("Named check for a document change", "add a Then or And line naming a backticked `grep`, `git grep`, `wc -l` or `test` command "
                                                               "that proves the change, such as `grep -c phrase FILE` with \"finds no match\" for removed text"))
    if new and kind == "Story":
        problems += count_value_problems(body) + analysis_problems(body) + suite_problems(body)
        if root is not None:
            problems += check_run_problems(body, root)
    if new:
        problems += discovery_problems(body, root)
    p = re.search(FIELDS_LINE + ".*?" + PRIORITY.pattern, body + " ", re.M | re.I)  # own line only: a quoted one never stands in
    if not p:
        problems.append(("Priority", "add `Priority: P0`, `P1` or `P2`"))
    elif p.group(1).upper() not in PRIORITIES:
        problems.append((f"Priority \"{p.group(1)}\" is not valid", "use P0, P1 or P2"))
    elif p.group(1).upper() == "P0" and kind == "Story" and intake.is_rewrite(body):
        problems.append(("Small change on a P0 story", "remove the `Rewrite:` line, because a rewrite that grows is discarded"))
    s = size_field(body)
    if not s:
        problems.append(("Size", "add `Size: XS`, `S`, `M`, `L` or `XL`"))
    elif s.group(1).upper() not in SIZES:
        problems.append((f"Size \"{s.group(1)}\" is not valid", "use XS, S, M, L or XL"))
    elif s.group(1).upper() in STAGE_SIZES and kind == "Story" and not UNSPLITTABLE_LINE.search(body):
        problems.append((f"Size {s.group(1).upper()} with no Unsplittable line",
                         "file the job as an epic of stages, with stage 0 naming the exact files (" + TEMPLATE +
                         ", \"A job over size M\"), or add `Unsplittable: <why one builder must hold it whole>`"))
    if not wt:
        problems.append(("Work type", "add `Work type: Story` or `Work type: Epic`"))
    elif work_type not in WORK_TYPES:
        problems.append((f"Work type \"{wt.group(1)}\" is not valid", "use Story or Epic"))
    elif work_type != kind:
        problems.append((f"Work type is {work_type} but this body is checked as a {kind.lower()}",
                         f"set `Work type: {kind}`"))
    if files and kind == "Story" and not AREA.search(body):
        problems.append(("Files area", "add a `Files area:` line naming the files the story changes, not a folder, as in " + TEMPLATE))
    if kind == "Story":
        problems += do_problems(body)
    for entry in files_of(body):
        if entry.endswith("/") or (root is not None and (Path(root) / entry).is_dir()):
            problems.append((f"Files area names the folder {entry}",
                             "name the files the story changes, because a folder holds back every story that touches a file inside it"))
    ln = LINE_NUMBER.search(FENCE.sub("", body)) if line_numbers else None
    if ln:
        problems.append((f"Line number \"{ln.group(0)}\" in the body",
                         "name the function, section or file instead, because a line number goes stale at the next commit"))
    ph = PLACEHOLDER.search(re.sub(r"`[^`]*`", "", body))
    if ph:
        problems.append((f"Unfilled placeholder {ph.group(0)}", "replace every <...> with the real text"))
    return problems


def repo_of(config):
    """(slug, root) of the repo `config` names, else (None, the current checkout's top)."""
    if config:
        cfg = json.loads(Path(config).read_text(encoding="utf-8"))
        return repo_name_guard.own_repo(cfg), Path(config).resolve().parent.parent
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return None, (top.stdout.strip() or None) if top.returncode == 0 else None


def name_problems(body, slug, root):
    """(part, fix) when the body names a repo other than the one it is filed in."""
    origin = (slug,) if slug else backlog_setup.origin_owner_name(Path(root or "."))
    names = repo_name_guard.others("/".join(origin)) if origin else []
    reason = repo_name_guard.refusal(body, names, root)
    return [("Another repo's name in the body", reason)] if reason else []


CHANGE_LINE = re.compile(r"^\W*Change:\s*(edit|repair|new)\s+"
                         r"(?:`([^`]+)`|([^\s:,`]+))"
                         r"(?:::([\w.]+))?"
                         r"[\s,-]+\w", re.I | re.M)
REPRODUCED_LINE = re.compile(r"^\W*Reproduced:.*`[^`]+`.*\w", re.I | re.M)
TEMPORARY_LINE = re.compile(r"^\W*Temporary:.*#\d+", re.I | re.M)  # a P0 patch that names the rewrite story
# shortcut: a repair is a commit whose subject says fix, repair, bug or no longer; add a word when a repair commit is missed.
REPAIR_SUBJECT = re.compile(r"\b(?:fix(?:es|ed)?|repair(?:s|ed)?|bug|no longer)\b", re.I)
REPAIR_LIMIT, REPAIR_DAYS = 2, 30
TESTS_LINE = re.compile(r"^\W*Tests:\W*(none|add|change|new)\b.*\w", re.I | re.M)
TESTS_MODE_LINE = re.compile(r"^\W*Tests:\W*(none|add|change|new)\b([^\n]*)$", re.I | re.M)


def recent_repairs(root, path, name):
    """The subjects of the commits of the last 30 days that repaired function NAME of PATH, read from git history.
    A function git cannot follow has none, so the story is not refused on a history that cannot be read."""
    log = gitfiles.out(Path(root), "log", f"--since={REPAIR_DAYS}.days.ago", "-s", "--format=%s", f"-L:{name}:{path}")
    return [subject for subject in log.splitlines() if REPAIR_SUBJECT.search(subject)]


def needs_rewrite(root, path, name, body=""):
    """The count of recent repairs of the function when it is at the limit and the BODY gives no way past it: a `Rewrite:` line, or a P0
    with a `Temporary:` line naming the rewrite story. Else 0. The bug intake's reader is asked for a rewrite on the same count."""
    if intake.is_rewrite(body):
        return 0
    urgent = (field(PRIORITY, body + " ") or [None, ""])[1].upper() == "P0" and TEMPORARY_LINE.search(body)
    count = 0 if urgent else len(recent_repairs(root, path, name))
    return count if count >= REPAIR_LIMIT else 0


def no_tests_problems(body, root):
    """(part, fix) for a `Tests: add` or `Tests: new` line that names no file on the repo's `tests.allow` list, when the
    repo's policy holds one. A repo with no such setting is unchanged."""
    allow = policy.tests_allow(policy.load(Path(root))) if root else None
    if allow is None:
        return []
    problems = []
    for mode, rest in TESTS_MODE_LINE.findall(body):
        if mode.lower() in ("add", "new") and not any(path in rest for path in allow):
            problems.append(("Tests line names a file outside tests.allow",
                             f"this repo holds no tests except {', '.join(sorted(allow)) or 'none'}: write "
                             "`Tests: none, because ...` or name a file on the allow list"))
    return problems


def plan_problems(body, root):
    """Each change of a new story names code that is there, and its tests are decided."""
    problems, changes = [], CHANGE_LINE.findall(body)
    if not changes:
        problems.append(("Change line", "read the code, then add `Change: edit|repair|new "
                         "FILE::FUNCTION, what changes` for each change"))
    for verb, backticked_path, unquoted_path, name in changes:
        path = backticked_path or unquoted_path
        file, last = Path(root) / path, (name.split(".")[-1] if name else "")
        text = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else None
        found = bool(last and text and re.search(rf"\b{re.escape(last)}\b", text))
        if verb.lower() == "new" and (found if last else text is not None):
            problems.append((f"Change: new {path}", "it exists, so write `edit` or `repair`"))
        elif verb.lower() != "new" and (text is None or (last and not found)):
            problems.append((f"Change: {verb} {path}", "not found in the repo: name the file "
                             "and function you read"))
        elif verb.lower() == "repair" and last and (count := needs_rewrite(root, path, last, body)):
            problems.append((f"Change: repair {path}::{last}",
                             f"it was repaired {count} times in {REPAIR_DAYS} days: ask for a rewrite of the whole job with a `Rewrite:` line, "
                             "or for a P0 add `Temporary: <the patch>, until #<the rewrite story>`"))
    if any(verb.lower() == "repair" for verb, _, _, _ in changes):
        if not REPRODUCED_LINE.search(body):
            problems.append(("Reproduced line", "a `repair` change needs `Reproduced: `COMMAND` and what it printed`"))
        if not intake.REPAIRS_LINE.search(body):
            problems.append(("Repairs line", "a `repair` change needs `Repairs: #<number>` naming the story that introduced the fault, "
                                             "or `Repairs: none found, because ...`, as in " + TEMPLATE))
    if not TESTS_LINE.search(body):
        problems.append(("Tests line", "add `Tests: none, because ...`, `Tests: add FILE, the "
                         "case` or `Tests: new FILE, because ...`"))
    else:
        problems += no_tests_problems(body, root)
    files_area_entries = files_of(body)
    creates_entries = set(intake.creates(body))
    for file_entry in files_area_entries:
        file_path = Path(root) / file_entry
        if not file_path.exists() and file_entry not in creates_entries:
            problems.append((f"Files area names {file_entry} which is not in the repo",
                             f"add `Creates: {file_entry}` naming it, since it is a new file"))
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("body_file", nargs="?", default="-", help="issue body file, or - for stdin")
    ap.add_argument("--title", default="", help="issue title, so a rewrite of a filed story is no overlap with itself")
    ap.add_argument("--offline", action="store_true", help="skip the read of open stories that lists the overlaps")
    ap.add_argument("--new", action="store_true", help="the body is a new filing, so a story needs its Repeatable and Left out lines")
    ap.add_argument("--config", help="the backlog config of the repo the story changes; without it the repo is the current directory's")
    args = ap.parse_args(argv)
    try:
        body = sys.stdin.read() if args.body_file == "-" else open(args.body_file, encoding="utf-8").read()
    except OSError as e:
        print(f"Cannot read the body: {e}", file=sys.stderr)
        return 2
    if not body.strip():
        print("The body is empty. Write it from " + TEMPLATE + ".", file=sys.stderr)
        return 1
    try:
        slug, root = repo_of(args.config)
    except (OSError, ValueError, KeyError) as e:
        print(f"Cannot read the repo from {args.config}: {e}", file=sys.stderr)
        return 2
    problems = check_body(body, line_numbers=True, files=True, root=root, fit=True, new=args.new, home=args.new)
    problems += name_problems(body, slug, root)
    for line in body.splitlines():
        if re.match(r"\W*Deletes:", line, re.I):
            problems += [(f"Reverses #{n}", f"add `Reverses #{n}:` with the figure #{n} "
                          "protected and how this story keeps it or why it no longer holds")
                         for n in re.findall(r"#(\d+)", line)
                         if not re.search(rf"^\W*Reverses #{n}:\W*\S", body, re.I | re.M)]
    if args.new and kind_of(body) == "Story":
        problems += plan_problems(body, root)
    if not args.offline and kind_of(body) == "Story":
        try:
            stories = open_stories(root, slug)
            if args.title and not args.new:  # a rewrite of a filed story is not an overlap with itself
                stories = {n: s for n, s in stories.items() if s.get("title") != args.title}
            problems += overlap_problems(body, stories)
            if args.new:
                problems += order_problems(body, stories)
        except RuntimeError as e:
            problems.append(("Overlap check", f"the open stories could not be read ({e}), so this story cannot be checked against them; "
                                              "run it again once gh can reach GitHub"))
    for part, fix in problems:
        print(f"MISSING {part}. Fix: {fix}")
    if problems:
        return 1
    print("Story format complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
