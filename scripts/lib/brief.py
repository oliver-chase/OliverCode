"""The builder's brief: the story, the code and map rows it names, and the rules that end at the commit."""

from __future__ import annotations

import ast
import re
import shlex
from pathlib import Path

from lib import agent_loop, gitfiles, intake, smoke_runner, standard
from lib.smoke_runner import SMOKE_MAX
from lib.claims import CHECK_SECTION
from lib.local_config import OC_ROOT

MEASURE = shlex.quote(str(OC_ROOT / "skills" / "audit" / "scripts" / "change_check.py"))
COMMIT_RULE = "- Reference the story as (#{n}) in every commit message\n"
MEASURE_RULE = "- Before you commit, run `python3 {measure}` and clean what it prints once; it refuses nothing\n"
FOUND_RULE = "- End your report with one line starting `Found:` for each problem outside your story that you did not fix, or none\n"
NOT_DONE_RULE = "- For each scenario your commit does not meet, end your report with one line starting `Not done:` that names it\n"
LAYER_RULE = "- This repo has docs/LAYERS.json: a new module goes in a layer there, and before you commit run `python3 scripts/lib/layer_check.py .` and fix what it prints\n"
WHOLE_SUITE = re.compile(r"scripts/validate\.sh|unittest\s+discover|unittest(?:\s+-\w+)*\s*[`\n]|\bpytest(?:\s+-\w+)*\s*[`\n]|\b(?:npm|yarn|make)\s+test\b")
WHOLE_RULE = "- The Check before landing command runs scripts/validate.sh or the whole test suite, which the runner runs after your commit, so skip it and run only the tests of the files you changed\n"
TARGETED_RULE = "- Before you commit, run the Check before landing command the story names\n"




def test_advice(repo=None) -> str:
    """What a headless builder may run: the repo's parallel runner when it has one, else only the covering test files with the repo's own tool; never the suite the landing runs once."""
    if repo and (Path(repo) / "scripts" / "lib" / "smoke_runner.py").is_file():
        return smoke_runner.ADVICE
    return f"The full suite is refused; the landing runs it once. Run only the test files that cover your change, at most {SMOKE_MAX}, with the repo's own test tool. {agent_loop.NAME_FILTER}"


def screen_rule(body: str) -> str:
    """The rule for a story that names a drawing, shared parts or controls: build from them and press each control."""
    lines = {k: v for k, v in intake.screens(body)[1].items() if v and not intake.NO_SCREEN.match(v)}
    if not lines:
        return ""
    named = "; ".join(f"{k.lower()}: {v}" for k, v in lines.items())
    return f"- This story names its screen ({named}). Build from the drawing, reuse the shared parts and press each control, naming each press in your report\n"


def check_rule(body: str, repo=None) -> str:
    """The builder's test rule, then its rule for the story's Check before landing: whole validation is the runner's, a targeted check is the builder's."""
    rule = f"- {test_advice(repo)}\n"
    if not (m := CHECK_SECTION.search(body or "")):
        return rule
    return rule + (WHOLE_RULE if WHOLE_SUITE.search(m.group(1)) else TARGETED_RULE)


STOPS_ASK = ("Do not repeat these. Find at least two other ways to meet the scenarios, such as doing the allowed part, using another command, or narrowing the scope, and try the cheapest. "
             "When one file or command is blocked, commit the rest and end your report with a line `Blocked: <it>` and the exact lines to apply. If no way exists, say exactly which you cannot read, run or write and stop.")


def stops_block(rows) -> str:
    """The block that opens the brief of a story whose latest stop added nothing new: each earlier stop with its reason, rounds and files touched."""
    lines = [f"- {row.get('reason') or row.get('code') or 'no reason'} (rounds: {row.get('rounds', 0)}; files: {', '.join(row.get('files') or ()) or 'none'})" for row in rows]
    return "Earlier stops of this story:\n" + "\n".join(lines) + f"\n{STOPS_ASK}\n\n"


def headless_brief(n: int, story: dict, extras: str = "", note: str = "", repo=None, stops=()) -> str:
    """The one brief a headless builder gets, for the drain (#877): the story, what it names, and rules that end at the commit.
    `extras` is text between the story and the rules, `note` says why an earlier builder stopped, `stops` are the story's stopped rows, and `repo` is the worktree (a docs/LAYERS.json repo gets the layer rule)."""
    builder, reader, why = intake.models(story, f"story-{n}")  # the same names the runner starts (#1015), and the rule that chose the builder (#1026)
    review = agent_loop.review_mode(intake.size_of(story), story.get("labels") or (), intake.files_area(story.get("body") or ""), intake.priority_of(story),
                                    intake.is_rewrite(story.get("body")))
    read = review == "full"
    review_note = (f"a fresh {reader.capitalize()} reader reads the commit before it lands" if read
                   else "repository validation and commit gates check the commit before it lands")
    model = f"Run on {builder.capitalize()} ({why}), and {review_note}"
    body = (story.get("body") or "").strip()
    layers = LAYER_RULE if repo and (Path(repo) / "docs" / "LAYERS.json").is_file() else ""
    rules = (f"Builder rules:\n{COMMIT_RULE.format(n=n)}{standard.rules_section('Brief', repo)}\n- {model}\n{MEASURE_RULE.format(measure=MEASURE)}{NOT_DONE_RULE}{FOUND_RULE}"
             f"{check_rule(body, repo)}{screen_rule(body)}{layers}").rstrip("\n")
    added = extras + chr(10) if extras else ""
    text = f"{stops_block(stops) if stops else ''}Story #{n}: {story['title']}\n\n{body}\n\n{added}{rules}\n"
    if note:
        text += f"\nAn earlier builder stopped here: {note}\nContinue from the work already in this worktree.\n"
    return text


EXCERPT_CHARS = 9000  # the most code a brief carries (#887)
CALLERS_PER_FUNCTION = 4
MAP_ROWS = 12  # the most docs/SYSTEM-MAP.md rows a brief carries (#2450)
TESTS_PER_FUNCTION = 4
TEST_PATH = re.compile(r"(^|/)(tests?/|test_)|_test\.|\.(test|spec)\.|Tests?\.(java|cs|php|kt|swift)$|_spec\.rb$")  # a test file in any language
CODE_SUFFIXES = (".py", ".go", ".js", ".jsx", ".ts", ".tsx", ".rs", ".java", ".kt", ".cs", ".rb", ".php", ".swift", ".c", ".h", ".cpp", ".pl")  # files whose functions a brief excerpts; docs and data are not
DECLARATION = re.compile(r"\b(?:function|func|fn|def|sub)\s+(?:\([^)]*\)\s*)?(\w+)")  # a function declared in a language other than Python


def _referencing_tests(repo: Path, name: str) -> list[tuple[str, str]]:
    """Up to TESTS_PER_FUNCTION (file, test_function) tuples where test files reference the name."""
    # gitfiles.run: sealed on a story worktree, so a planted gitattributes filter or textconv sees no owner sign-in (#3686)
    ran = gitfiles.run(repo, "grep", "-l", re.escape(name), timeout=30)
    all_files = ran.stdout.splitlines()
    test_files = [f for f in all_files if TEST_PATH.search(f)]
    found = []
    for test_file in test_files:
        try:
            text = (repo / test_file).read_text(encoding="utf-8")
            tree = ast.parse(text) if test_file.endswith(".py") else None
        except (OSError, SyntaxError, ValueError):
            continue
        if tree is None:  # another language: the first line that names it stands for the test
            hit = next((ln.strip() for ln in text.splitlines() if re.search(rf"\b{re.escape(name)}\b", ln)), "")
            if hit:
                found.append((test_file, hit[:80]))
            if len(found) >= TESTS_PER_FUNCTION:
                return found
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                # Check if this test function references the name
                source = "\n".join(text.splitlines()[node.lineno - 1:node.end_lineno])
                if re.search(rf"\b{re.escape(name)}\b", source):
                    found.append((test_file, node.name))
                    if len(found) >= TESTS_PER_FUNCTION:
                        return found
    return found


def _test_source(repo: Path, test_file: str, test_func: str) -> str:
    """The source of one Python test function, or '' for another language or a file that cannot be read."""
    if not test_file.endswith(".py"):
        return ""
    return next((source for name, source in _functions(repo / test_file, test_func) if name == test_func), "")


def _functions(path: Path, body: str) -> list[tuple[str, str]]:
    """(name, source) of each function in a file whose name the story text mentions; another language's source runs from its declaration to the next blank line."""
    try:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text) if path.suffix == ".py" else None
    except (OSError, SyntaxError, ValueError):
        return []
    lines = text.splitlines()
    if tree is None:
        found = []
        for i, line in enumerate(lines):
            m = DECLARATION.search(line)
            if m and re.search(rf"\b{re.escape(m[1])}\b", body) and m[1] not in dict(found):
                end = next((j for j in range(i, min(i + 40, len(lines))) if not lines[j].strip()), min(i + 40, len(lines)))
                found.append((m[1], "\n".join(lines[i:end])))
        return found
    return [(node.name, "\n".join(lines[node.lineno - 1:node.end_lineno])) for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and re.search(rf"\b{re.escape(node.name)}\b", body)]


def _callers(repo: Path, name: str, skip: str) -> list[str]:
    """Up to CALLERS_PER_FUNCTION `file:line: code` lines in the repo that call the function, not counting its own definition."""
    module = Path(skip).stem
    ran = gitfiles.run(repo, "grep", "-n", "-E", rf"(^|[^A-Za-z0-9_]){name}\(", "--", f"*{Path(skip).suffix}", timeout=30)
    found = []
    for line in ran.stdout.splitlines():
        if re.search(rf"(def|function|func|fn|sub) +(\([^)]*\) *)?{re.escape(name)}\b", line) or line.startswith(skip + ":"):
            continue
        # a hit on another object's method (json.load for load) is dropped; module.name stays when that module is the one defining it
        parts = line.split(":", 2)
        if len(parts) >= 3 and (dotted := re.findall(rf"([A-Za-z0-9_.]*)\.{re.escape(name)}\(", parts[2])) \
                and not any(owner.rsplit(".", 1)[-1] == module for owner in dotted):
            continue
        found.append(line)
    return found[:CALLERS_PER_FUNCTION]


def map_rows(body: str, repo, stories=None, product_facts: str = "", facts_file=None) -> list[str]:
    """The docs/SYSTEM-MAP.md rows that name a Files area path or its folder, at most MAP_ROWS; [] when the repo has no map.
    With `facts_file`, also writes the map rows, the open `stories` whose Files area overlaps this ask and `product_facts` as one facts file for the role read's agents."""
    try:
        text = (Path(repo) / "docs" / "SYSTEM-MAP.md").read_text(encoding="utf-8")
    except OSError:
        text = None
    found = []
    if text is not None:
        area = [p for p in intake.files_area(body) if intake.PATH_LIKE.search(p)]
        named = intake.folders(area, repo)
        folders = [p.rstrip("/") if p in named else Path(p).parent.as_posix() for p in area]
        rows = [line for line in text.splitlines() if line.startswith("| ")]
        found = [line for folder in folders for line in rows if line.split("|")[1].strip() == folder]
        found += [line for path in area for line in rows if path in re.split(r"[|,\s`]+", line)]
        found = list(dict.fromkeys(found))[:MAP_ROWS]
    if facts_file is not None:
        related = intake.related_to(body, stories or {})
        parts = ["Job rows:\n" + "\n".join(found) if found else "Job rows: none.",
                 ("Open stories touching this ask: " + ", ".join(f"#{n}" for n in related) + ".") if related
                 else "Open stories touching this ask: none."]
        if product_facts:
            parts.append("docs/PRODUCT.md data sources:\n" + product_facts)
        Path(facts_file).write_text("\n\n".join(parts) + "\n", encoding="utf-8")
    return found


def modules(created: list[str], repo) -> list[str]:
    """Each Python module already in the folder of a created file, as `path: first docstring line`, so the new file is weighed against them (#2450)."""
    out = []
    for folder in dict.fromkeys(Path(repo) / Path(c).parent for c in created):
        for f in sorted(folder.glob("*.py")):
            try:
                doc = (ast.get_docstring(ast.parse(f.read_text(encoding="utf-8"))) or "").partition("\n")[0]
            except (OSError, SyntaxError, ValueError):
                doc = ""
            out.append(f.relative_to(repo).as_posix() + (f": {doc}" if doc else ""))
    return out


def file_excerpts(body: str, repo) -> str:
    """The brief's repo facts: named code and map rows, or ''."""
    repo, parts, total, out = Path(repo), [], 0, ""
    for rel in intake.files_area(body):
        if not rel.endswith(CODE_SUFFIXES):
            continue
        for name, source in _functions(repo / rel, body):
            if total >= EXCERPT_CHARS:  # the budget is full, so no further grep for callers or tests
                continue
            callers = _callers(repo, name, rel)
            tests = _referencing_tests(repo, name) if total + len(callers) * 20 <= EXCERPT_CHARS else []
            called = "\nCallers:\n" + "\n".join(f"  {c}" for c in callers) if callers else ""
            test_lines, kept = [], []
            for test_file, test_func in tests:
                test_line = f"{test_file}: {test_func}"
                if len("\n".join(test_lines + [test_line])) <= 200:  # reasonable space for tests section
                    test_lines.append(test_line)
                    kept.append((test_file, test_func))
            tested = "\nTests:\n" + "\n".join(f"  {t}" for t in test_lines) if test_lines else ""
            part = f"{rel}: {name}\n```{Path(rel).suffix[1:]}\n{source}\n```" + called + tested
            if total + len(part) <= EXCERPT_CHARS:  # a part too large for what is left is skipped alone, and the smaller ones after it still appear
                for test_file, test_func in kept:  # each named Python test's source while the budget allows; its name prints either way
                    src = _test_source(repo, test_file, test_func)
                    block = f"\n{test_file}: {test_func}\n```py\n{src}\n```" if src else ""
                    if block and total + len(part) + len(block) <= EXCERPT_CHARS:
                        part += block
                parts.append(part)
                total += len(part)
    out = "".join(part + "\n\n" for part in parts)
    rows = map_rows(body, repo)
    sections = []
    if out:
        sections.append(f"Code the story names:\n\n{out}")
    if rows:
        sections.append("The docs/SYSTEM-MAP.md rows for the paths the story names:\n" + "\n".join(rows) + "\n")
    return "\n".join(sections)
