#!/usr/bin/env python3
"""Check that an issue body follows references/story-template.md.

Usage: check_story_format.py [BODY_FILE|-] [--title TITLE] [--offline] [--new] [--config CONFIG]
Reads the body from BODY_FILE, or from stdin when the file is omitted or "-". Prints each
missing part with its fix and exits 1 when any part is missing, 0 when the body is complete,
2 on a usage error. A story also lists each open story whose Files area shares a file or folder
with it, read once through gh; `--offline` skips that read. `--new` is for a body being filed
for the first time and requires a story's Repeatable and Left out lines. `--config` names the repo the story
changes, which is the current directory's without it.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
# the origin slug and the open-stories read; intake is also the land gate's Removes reader
from lib import backlog_setup, intake, limits  # noqa: E402
from lib import repo_name_guard  # noqa: E402

STORY_SENTENCE = re.compile(r"\bAs (?:the|an?)\s+[^,\n]+?,?\s+I want\s+.+?,\s*so that\s+\S", re.I | re.S)
EPIC_LINE = re.compile(r"^\s*Epic:\s*(?:[\w.-]+/[\w.-]+)?#\d+\s*$", re.M)
BLOCKER_VALUE = re.compile(r"(?:none\b|(?:[\w.-]+/[\w.-]+)?#\d+)", re.I)  # what a Blocked by line must start with
FENCE = re.compile(r"^\s*```.*?^\s*```", re.M | re.S)
LINE_NUMBER = re.compile(r"\blines? \d+\b|[\w/.-]+\.(?:py|sh|md|js|ts|tsx|jsx|json|ya?ml|go|rb|rs|java|c|h|cpp|txt):\d+\b", re.I)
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
ASK_TEXT = re.compile(r"\bAs (?:the|an?)\s.*?\bI want\s+(.*?)(?=,?\s*\bso that\b|\n\s*\n|\Z)", re.I | re.S)
SCENARIO_LINE = re.compile(r"^\s*(?:Scenario(?: Outline)?:|Given\b|When\b|Then\b|And\b|But\b).*$", re.M)
QUOTED = re.compile(r'"[^"\n]*"|`[^`\n]*`')
LINE_TARGET = re.compile(r"\b(?:under|below|within|(?:fewer|less|no more) than|at most|(?:in|to) (?:about|around|roughly))\s+"
                         r"(?:(?:about|around|roughly)\s+)?~?\d[\d,]*\s+lines?\b|\b\d[\d,]*\s+lines?\s+or\s+(?:fewer|less)\b", re.I)
# shortcut: word lists, so other words ("delete", "drop") pass, and a sentence ending "tries to remove tests" or "when its
# tests are removed" is refused; tighten them when either is filed. The code noun is the verb's object or subject, so a bug
# where code removes something else passes.
CODE_NOUN = r"(?:code|modules?|scripts?|functions?|helpers?|commands?|hooks?|features?|tests?|lines|duplicat\w*)\b"
OBJECT = r"(?:\s+(?!(?:before|after|when|while|if|because|from|until|unless|that|which)\b)[\w'-]+,?){0,4}?\s+" + CODE_NOUN
NOUN_ENDS = r"(?=\s*(?:$|[,.;:]|(?:and|down|from|in|into|to|with)\b))"  # so "test" in "test worktrees" is not the noun
SHRINK = re.compile(
    # leading: "Remove the dead helpers", "Removing the dead helpers", "Tests: consolidation of the test helpers"
    r"^(?:[\w-]+:\s*)?(?:to\s+)?(?:remov(?:es?|ing|al\s+of)|cut(?:s|ting)?|shrink(?:s|ing)?|merg(?:es?|ing)"
    r"|consolidat(?:es?|ing|ion\s+of))\b" + OBJECT
    # asked of someone: "OliverCode to remove the unused commands"
    + r"|\bto\s+(?:remove|cut|shrink|merge|consolidate)\b" + OBJECT + NOUN_ENDS
    # the result: "unused features are removed", "the dead code to be removed", "the drain module to shrink"
    + r"|\b" + CODE_NOUN + r"(?:\s+files)?(?:\s+(?:should|must|can|will|to))?(?:\s+(?:are|is|be|being|gets?))?(?:\s+\w+ly)?"
    r"\s+(?:removed|cut|merged|consolidated|shrunk|shrinks?)" + NOUN_ENDS, re.I)
TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__|fixtures)/|(?:^|/)test_[^/]*$|[._](?:test|spec)\.\w+$")
GUIDE_PATH = re.compile(r"(?:^|/)docs/.+\.md$|(?:^|/)(?:README|CHANGELOG)(?:\.md)?$", re.I)  # tests and guides do not count toward the file limit
REMOVES_ASSERTIONS = re.compile(r"^\W*Removes assertions:", re.I | re.M)
# shortcut: a bullet that names any assert word, so a cut that only mentions one is refused too; tighten when one is filed.
CUTS_ASSERTION = re.compile(r"^\s*[-*]\s*(?i:remove|delete|cut|drop)\b[^\n]*?\bassert\w*", re.M)
DO_LIST = re.compile(r"^\*\*Do\*\*[ \t]*$(.*?)(?=^\*\*[^*\n]+\*\*[ \t]*$|\Z)", re.M | re.S)
DELETES_TEST = re.compile(r"^\s*[-*]\s*(?i:delete|remove)\b[^\n]*?(?:\btest_\w+|\bTest[A-Z]\w*)", re.M)  # a Do bullet deleting a named test

PRIORITIES = ("P0", "P1", "P2")
SIZES = ("XS", "S", "M", "L", "XL")
MAX_FILES = 5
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


def kind_of(body, kind=None):
    """The kind a body is checked as: the one asked for, else its Work type line, else a story."""
    wt = field(WORK_TYPE, body)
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


def paths_of(body):
    """The Files area paths the size limits count. A note in brackets and a joining word are not paths, and a word with
    no slash or dot counts only when it stands alone, as `Makefile` does."""
    area = AREA.search(body)
    text = re.sub(r"(?<!\S)\([^()]*\)", " ", area.group(1)) if area else ""
    # A path in backticks is one entry even when it holds spaces, read as intake reads it.
    paths = {intake.read_entry(s.strip()) for s in re.findall(r"`([^`]*)`", text) if s.strip()}
    text = re.sub(r"`[^`]*`", " ", text)
    # shortcut: extensionless files separated by spaces alone are not counted, split on them when a story files that
    for item in re.split(r"[,;]|(?<!\S)(?:and|plus|&)(?!\S)", text):
        words = [w for w in (intake.read_entry(t) for t in item.split()) if w]
        paths.update(w for w in words if len(words) == 1 or re.search(r"[/.]", w))
    return paths


def size_problems(body, size, title=""):
    """(part, fix) for each way a story is too large for the drain to build and land."""
    problems = []
    if size in ("L", "XL"):
        problems.append((f"Size {size} is too large for a Story",
                         "a Story is S or M at most, and the work becomes an Epic over S and M stories split by file group"))
    entries = paths_of(body)
    code = [e for e in entries if not TEST_PATH.search(e) and not GUIDE_PATH.search(e)]
    counted = code or entries  # a story that names no code file counts every file it names
    if len(counted) > MAX_FILES:
        problems.append((f"Files area names {len(counted)} {'code ' if code else ''}files",
                         "split it into stories of five code files or fewer, each with its own tests and guides" if code
                         else "split it into stories of five files or fewer, one fix each"))
    target = LINE_TARGET.search(QUOTED.sub("", "\n".join(SCENARIO_LINE.findall(body))))
    if target:
        problems.append((f"Line target \"{target.group(0)}\" in a scenario",
                         "state the behavior to keep, one module per story, with no line target"))
    ask = ASK_TEXT.search(body.replace("*", ""))
    if size == "M" and any(SHRINK.search(text.strip()) for text in (title, ask.group(1) if ask else "")):
        problems.append(("Size M for a story that shrinks or removes code", "file one S story per module"))
    do = DO_LIST.search(body)
    if do and DELETES_TEST.search(do.group(1)) and not intake.REMOVES.search(body):
        problems.append(("Removes tests line for the tests the Do list deletes",
                         "write `Removes tests: tests/test_x.py::test_a_thing, or tests/test_x.py::Class::test_a_thing` above "
                         "`Files area:`, naming each test it deletes, as in " + TEMPLATE))
    if do and CUTS_ASSERTION.search(do.group(1)) and not REMOVES_ASSERTIONS.search(body):
        problems.append(("Removes assertions line for the assertions the Do list cuts",
                         "write `Removes assertions: file::test` above `Files area:`, naming the test each cut assertion stays in, as in " + TEMPLATE))
    return problems


def named_code(body, answer):
    """True when the Fit answer names a path, or a backticked name, that the Files area or the coverage line also names."""
    names = re.findall(r"`([^`\n]+)`", answer) + re.findall(r"[\w.-]*[/.][\w./-]*\w", answer)
    where = " ".join(m.group(1) for m in (AREA.search(body), COVERAGE_TEXT.search(body)) if m)
    return any(n in where for n in names)


def removes_form_problems(body):
    """(part, fix) for each Removes tests entry without "::", which the land gate drops without a word."""
    return [(f"Removes tests entry \"{t}\" has no file", "write it as FILE.py::test_a_thing, or FILE.py::Class::test_a_thing")
            for line in intake.REMOVES.findall(body) for t in intake._tokens(line) if "::" not in t]


def check_body(body, kind=None, line_numbers=False, root=None, files=False, fit=False, title="", new=False):
    """Return a list of (missing part, fix) for the body. An empty list means it is complete.

    A story always requires its Blocked by line. `line_numbers=True` flags a line number, set by the command and
    settle_stopped; the library default leaves it off so intake's scan and the generated bodies are judged as they were.
    `files=True` requires the Files area line of a story, which dispatch needs; the command sets it.
    `root` is the repo the story changes, so a Files area entry that is a folder there is named.
    `fit=True` requires a story's Fit line, a second-opinion result on its coverage line, and a `Deletes:` line when the Fit
    line says it replaces or reworks something; the command, bug intake and settle_stopped set it.
    `new=True` requires a story's Repeatable and Left out lines; only the command's `--new` sets it, so a filed story is not judged.
    A story's size limits always apply, and the shrink rule reads `title` and what the story sentence asks for.
    """
    problems = []
    wt = field(WORK_TYPE, body)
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
    if new and kind == "Story" and not REPEATABLE_LINE.search(body):
        problems.append(("Repeatable line", "add `Repeatable: yes, <how it applies again>` or `Repeatable: no, <why it is one time>`, "
                                            "as in " + TEMPLATE))
    if new and kind == "Story" and not LEFT_OUT_LINE.search(body):
        problems.append(("Left out line", "add `Left out: <what a larger version would add>, because <why it is left out>`, "
                                          "as in " + TEMPLATE))
    p = re.search(FIELDS_LINE + ".*?" + PRIORITY.pattern, body + " ", re.M | re.I)  # own line only: a quoted one never stands in
    if not p:
        problems.append(("Priority", "add `Priority: P0`, `P1` or `P2`"))
    elif p.group(1).upper() not in PRIORITIES:
        problems.append((f"Priority \"{p.group(1)}\" is not valid", "use P0, P1 or P2"))
    s = field(SIZE, body + " ")
    if not s:
        problems.append(("Size", "add `Size: XS`, `S`, `M`, `L` or `XL`"))
    elif s.group(1).upper() not in SIZES:
        problems.append((f"Size \"{s.group(1)}\" is not valid", "use XS, S, M, L or XL"))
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
        problems += size_problems(body, s.group(1).upper() if s else "", title)
    problems += removes_form_problems(body)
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
        return f"{cfg['repoOwner']}/{cfg['repoName']}", Path(config).resolve().parent.parent
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return None, (top.stdout.strip() or None) if top.returncode == 0 else None


def name_problems(body, slug, root):
    """(part, fix) when the body names a repo other than the one it is filed in."""
    origin = (slug,) if slug else backlog_setup.origin_owner_name(Path(root or "."))
    names = repo_name_guard.others("/".join(origin)) if origin else []
    reason = repo_name_guard.refusal(body, names)
    return [("Another repo's name in the body", reason)] if reason else []


CHANGE_LINE = re.compile(r"^\W*Change:\s*(edit|repair|new)\s+`?([^\s:`,]+)(?:::([\w.]+))?`?"
                         r"[\s,-]+\w", re.I | re.M)
TESTS_LINE = re.compile(r"^\W*Tests:\W*(none|add|change|new)\b.*\w", re.I | re.M)

def plan_problems(body, root):
    """Each change of a new story names code that is there, and its tests are decided."""
    problems, changes = [], CHANGE_LINE.findall(body)
    if not changes:
        problems.append(("Change line", "read the code, then add `Change: edit|repair|new "
                         "FILE::FUNCTION, what changes` for each change"))
    for verb, path, name in changes:
        file, last = Path(root) / path, name.split(".")[-1]
        text = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else None
        found = bool(last and text and re.search(rf"\b{re.escape(last)}\b", text))
        if verb.lower() == "new" and (found if last else text is not None):
            problems.append((f"Change: new {path}", "it exists, so write `edit` or `repair`"))
        elif verb.lower() != "new" and (text is None or (last and not found)):
            problems.append((f"Change: {verb} {path}", "not found in the repo: name the file "
                             "and function you read"))
    if not TESTS_LINE.search(body):
        problems.append(("Tests line", "add `Tests: none, because ...`, `Tests: add FILE, the "
                         "case` or `Tests: new FILE, because ...`"))
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("body_file", nargs="?", default="-", help="issue body file, or - for stdin")
    ap.add_argument("--title", default="", help="issue title, read by the size check")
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
    problems = check_body(body, line_numbers=True, files=True, root=root, fit=True, title=args.title, new=args.new)
    problems += name_problems(body, slug, root)
    for start, reads, form in (("Adds:", limits.ADDS, "Adds: about N lines"),
                               ("Long function:", limits.LONG_FUNCTION,
                                "Long function: NAME, about N lines, because REASON")):
        problems += [(f'"{start}" line "{line.strip()}" is not in the form the gates read',
                      f"write it as `{form}`") for line in body.splitlines()
                     if re.match(rf"\W*{start}", line, re.I) and not reads.match(line)]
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
