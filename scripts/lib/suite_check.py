"""A repo's test suite, read for waste: serial test runs, one command run twice, and a test file nothing runs (#1646).

check(root) reads the validation script (scripts/validate.sh, and any shell script a test-related command in it runs), the git
hooks in .githooks/, docs/SUITE-CHECKS.json and the workflows in .github/workflows/, and returns the findings. It reads files only:
it runs no command and makes no model call, so a check leaves the repo and the machine as it found them.

The findings:
  serial     None, or {"places", "in_loop", "offer", "offer_blocked_by"}: the test runs that are not the parallel runner, when the
             repo runs no parallel runner or runs one inside a loop. `offer` names the parallel runner only when every test file is
             a unittest module in a folder that runner runs; otherwise `offer_blocked_by` says which file rules it out.
  repeated   [{"command", "places"}]: one command the sources run from two or more places, each place as file:line.
  dead       [{"file", "looked_in"}]: a test file that no run reaches, with the files that were read. Empty whenever `unknown` is not.
  unknown    [{"where", "command"}]: a test-related command this check cannot follow. Its presence makes `dead` empty.
  sources    the files read, in order.
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
import shlex
from pathlib import Path
from typing import NamedTuple


PARALLEL_RUNNER = "scripts/smoke_runner.py"  # the name a repo holds the shared runner under (cmd_fleet.RUNNER)
DEFAULT_FOLDERS = ("tests", "skills/*/scripts")  # the folders the parallel runner reads when given no FOLDER argument
RUNNERS = frozenset({"python", "python3", "pytest", "bash", "sh", "node", "npm", "npx", "make", "go", "yarn", "pnpm", "cargo",
                     "olivercode", "eval", "xargs", "find", "env", "timeout", "parallel"})
TEST_WORD = re.compile(r"\btests?\b|unittest|pytest|smoke_runner|\btest_\w*", re.IGNORECASE)
ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
VALUE_FLAGS = frozenset({"-s", "-t", "-p", "-k", "-m", "-c", "-o", "-n", "--rootdir"})  # flags whose next word is their value
PROBLEM_LEAD = re.compile(r"(?:^|[\s=(])(?:python3?|pytest|bash|sh|node|npm|npx|make|go|olivercode|xargs|eval|find)\s")
RUN_KEY = re.compile(r"^(\s*)(?:-\s+)?run:\s*(.*?)\s*$")


class Run(NamedTuple):
    where: str       # file:line
    text: str        # the command with variables resolved, env words removed, joined by spaces
    loop: bool       # inside a for or while loop
    argv: list | None  # the words, or None when the line could not be split
    problem: str | None  # "unresolved", "unparsed" or "heredoc" when the command cannot be followed
    related: bool    # the command names a test, unittest, pytest or the runner


def _segment(line: str) -> str | None:
    """The first command of a shell line, with keywords, a loop header and redirections removed. None for a line that runs nothing."""
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    if re.match(r"(for|while|until)\b", text):
        if not re.search(r"\bdo\b", text):
            return None  # a loop header whose body is on the lines below
        text = re.split(r"\bdo\b", text, maxsplit=1)[1]
    while True:  # a line can lead with several keywords, such as `if ! cmd`
        stripped = re.sub(r"^(?:if|then|else|elif|do|while|until|!|\{)(?=\s|$)\s*", "", text)
        if stripped == text:
            break
        text = stripped
    text = re.split(r"\s*(?:&&|\|\||;|\|)\s*", text, maxsplit=1)[0]
    text = re.sub(r"(?:^|\s)\d*[<>]+&?\S*", " ", text)
    return text.strip() or None


def _resolve(text: str, env: dict) -> str:
    return re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: env.get(m.group(1) or m.group(2), m.group(0)), text)


def _env(lines: list[str], rel: str) -> dict:
    """The variables a file's commands can use: its own folder as SCRIPT_DIR, the repo root as REPO_ROOT, and each plain top-level
    assignment. An assignment that runs a command (`$(...)`) keeps its name unresolved, so a command using it is unknown."""
    env = {"SCRIPT_DIR": posixpath.dirname(rel) or ".", "REPO_ROOT": "."}
    for line in lines:
        m = re.match(r"^([A-Za-z_]\w*)=(.*?)\s*$", line)
        if m and "$(" not in m.group(2) and "`" not in m.group(2):
            env[m.group(1)] = _resolve(m.group(2).strip("\"'"), env)
    return env


def _parse(line: str, env: dict, where: str, loop: bool) -> Run | None:
    seg = _segment(line)
    if seg is None:
        return None
    resolved = _resolve(seg, env)
    related = bool(TEST_WORD.search(resolved))
    try:
        argv = shlex.split(resolved, comments=True)
    except ValueError:
        if PROBLEM_LEAD.search(resolved):  # a command split over lines, such as python3 -c '...'
            return Run(where, resolved, loop, None, "unparsed", related)
        return None
    while argv and ASSIGN.match(argv[0]):
        argv.pop(0)
    if not argv or not (argv[0] in RUNNERS or argv[0].endswith((".sh", ".py"))):
        return None
    problem = "heredoc" if "<<" in line else None
    if any(re.search(r"[$`]", word) for word in argv):
        problem = "unresolved"
    return Run(where, " ".join(argv), loop, argv, problem, related)


def _shell_runs(rel: str, text: str, start: int = 1) -> list[Run]:
    lines = text.splitlines()
    env = _env(lines, rel)
    depth = 0
    runs = []
    for number, line in enumerate(lines, start):
        s = line.strip()
        opener = re.match(r"(for|while|until)\b", s)
        if re.match(r"done\b", s):
            depth = max(0, depth - 1)
            continue
        loop = depth > 0 or bool(opener and re.search(r"\bdo\b", s))
        if opener and not re.search(r"\bdone\s*$", s):
            depth += 1
        run = _parse(line, env, f"{rel}:{number}", loop)
        if run:
            runs.append(run)
    return runs


def _yaml_runs(rel: str, text: str) -> list[Run]:
    """The `run:` steps of a workflow: a one-line value, or a block scalar read by its indentation."""
    lines = text.splitlines()
    runs, i = [], 0
    while i < len(lines):
        m = RUN_KEY.match(lines[i])
        if not m:
            i += 1
            continue
        indent, value = len(m.group(1)), m.group(2)
        if re.fullmatch(r"[|>][-+]?", value):
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > indent):
                j += 1
            runs += _shell_runs(rel, "\n".join(lines[i + 1:j]), i + 2)
            i = j
        else:
            runs += _shell_runs(rel, value, i + 1)
            i += 1
    return runs


def _json_runs(rel: str, text: str) -> list[Run]:
    """The `command` of each check in docs/SUITE-CHECKS.json, placed on the line that holds it."""
    lines = text.splitlines()
    try:
        checks = json.loads(text).get("checks", [])
    except (ValueError, AttributeError):
        return []
    runs = []
    for check in checks if isinstance(checks, list) else []:
        command = check.get("command") if isinstance(check, dict) else None
        if not isinstance(command, str):
            continue
        needle = json.dumps(command)[1:-1]
        number = next((n for n, line in enumerate(lines, 1) if needle in line), 1)
        runs += _shell_runs(rel, command, number)
    return runs


def _read(root: Path, rel: str) -> list[Run]:
    text = (root / rel).read_text(encoding="utf-8", errors="replace")
    if rel.endswith(".json"):
        return _json_runs(rel, text)
    if rel.endswith((".yml", ".yaml")):
        return _yaml_runs(rel, text)
    return _shell_runs(rel, text)


def _primary(root: Path) -> list[str]:
    """The sources every check reads: the validation script, the git hooks, the suite check list and the workflows."""
    rels = []
    if (root / "scripts/validate.sh").is_file():
        rels.append("scripts/validate.sh")
    for folder, suffixes in ((".githooks", None), (".github/workflows", (".yml", ".yaml"))):
        path = root / folder
        if path.is_dir():
            rels += sorted(f"{folder}/{p.name}" for p in path.iterdir()
                           if p.is_file() and not p.name.startswith(".") and (suffixes is None or p.suffix in suffixes))
    if (root / "docs/SUITE-CHECKS.json").is_file():
        rels.append("docs/SUITE-CHECKS.json")
    return rels


def _test_files(root: Path) -> list[str]:
    """Every test_*.py in the repo, by repo-relative path. Hidden folders, node_modules and caches are skipped."""
    found = []
    for path in root.rglob("test_*.py"):
        parts = path.relative_to(root).parts[:-1]
        if any(p.startswith(".") or p in ("node_modules", "__pycache__") for p in parts) or not path.is_file():
            continue
        found.append(path.relative_to(root).as_posix())
    return sorted(found)


def _in_default_folder(rel: str) -> bool:
    folder = posixpath.dirname(rel) or "."
    return any(fnmatch.fnmatch(folder, pattern) for pattern in DEFAULT_FOLDERS)


def _is_unittest(root: Path, rel: str) -> bool:
    text = (root / rel).read_text(encoding="utf-8", errors="replace")
    return bool(re.search(r"^\s*(?:import unittest|from unittest)\b", text, re.MULTILINE))


def _offer(root: Path, tests: list[str]) -> tuple[str | None, str | None]:
    if not tests:
        return None, "the repo has no test file"
    for rel in tests:
        if not _in_default_folder(rel):
            return None, f"{rel} is outside the folders the parallel runner reads"
        if not _is_unittest(root, rel):
            return None, f"{rel} is not a unittest module"
    return PARALLEL_RUNNER, None


def _kind(argv: list[str]) -> tuple[str, int | None]:
    """What a command runs, and the index of the file it runs: test, runner, shell, script or other."""
    script = None
    if argv[0].startswith("python") and len(argv) > 1 and not argv[1].startswith("-"):
        script = (argv[1], 1)
    elif argv[0] in ("bash", "sh"):
        first = next((i for i, word in enumerate(argv) if i and not word.startswith("-")), None)
        script = (argv[first], first) if first is not None else None
    elif argv[0].endswith((".sh", ".py")):
        script = (argv[0], 0)
    if script and script[0].endswith(".sh"):
        return "shell", script[1]
    if script and script[0].endswith("smoke_runner.py"):
        return "runner", script[1]
    if argv[0] == "pytest" or ("-m" in argv and argv.index("-m") + 1 < len(argv) and argv[argv.index("-m") + 1] in ("unittest", "pytest")):
        return "test", None
    if script and script[0].endswith(".py") and posixpath.basename(script[0]).startswith("test_"):
        return "test", script[1]
    return ("script", script[1]) if script else ("other", None)


def _under(spec: str):
    """Files at or under a repo-relative path. A run that names '.' or no path reaches every file."""
    spec = posixpath.normpath(spec.split("::", 1)[0])
    if spec == ".":
        return lambda rel: True
    return lambda rel: rel == spec or rel.startswith(spec + "/")


def _in_folder(spec: str):
    """The test files directly in a folder the parallel runner reads, where a glob such as skills/*/scripts names several."""
    spec = posixpath.normpath(spec)
    return lambda rel: fnmatch.fnmatch(posixpath.dirname(rel) or ".", spec)


def _positional(args: list[str]) -> list[str]:
    out, skip = [], False
    for word in args:
        if skip:
            skip = False
        elif word in VALUE_FLAGS:
            skip = True
        elif not word.startswith("-"):
            out.append(word)
    return out


def _reach(argv: list[str], kind: str, at: int | None) -> list:
    """Predicates on a repo-relative file path, true for each test file a run of this command reaches."""
    if kind == "runner":
        folders = argv[at + 1:][1:]
        return [_in_folder(f) for f in folders] or [_in_folder(f) for f in DEFAULT_FOLDERS]
    if argv[0] == "pytest":
        args = argv[1:]
    elif argv[0].startswith("python") and "-m" in argv:
        i = argv.index("-m")
        module = argv[i + 1] if i + 1 < len(argv) else ""
        args = argv[i + 2:]
        if module == "pytest":
            return [_under(p) for p in _positional(args)] or [_under(".")]
        if module == "unittest":
            positional = _positional(args)
            if not positional or positional == ["discover"]:
                # shortcut: discover with no start folder is taken to reach every test file, upgrade when a repo names its tests by folder
                start = args[args.index("-s") + 1] if "-s" in args and args.index("-s") + 1 < len(args) else "."
                return [_under(start)]
            parts = {part for name in positional for part in name.split(".")}
            return [lambda rel, parts=parts: rel.endswith(".py") and posixpath.basename(rel)[:-3] in parts]
    if argv[0] == "pytest":
        return [_under(p) for p in _positional(args)] or [_under(".")]
    return [_under(argv[at])] if at is not None else [_under(".")]


def check(root) -> dict:
    """The findings for the repo at `root`. Reads files only; see the module docstring for each key."""
    root = Path(root)
    sources: list[str] = []
    runs: list[Run] = []
    queue = _primary(root)
    while queue:
        rel = queue.pop(0)
        if rel in sources or not (root / rel).is_file():
            continue
        sources.append(rel)
        found = _read(root, rel)
        runs += found
        for run in found:  # a shell script a test-related command runs is read too, so its own runs count
            if run.related and run.argv and not run.problem:
                kind, at = _kind(run.argv)
                if kind == "shell" and at is not None:
                    queue.append(posixpath.normpath(run.argv[at]))

    preds: list = []
    test_runs: list[Run] = []
    runner_runs: list[Run] = []
    unknown: list[dict] = []
    for run in runs:
        if not run.related:
            continue
        kind, at = _kind(run.argv) if run.argv else ("other", None)
        if kind == "runner":
            runner_runs.append(run)
        elif kind == "test":
            test_runs.append(run)  # counted for serial even when its files are unknown, since a loop still runs them one at a time
        if run.problem or run.argv is None:
            unknown.append({"where": run.where, "command": run.text})  # the files it reaches cannot be told
        elif kind == "shell":
            if posixpath.normpath(run.argv[at]) not in sources:
                unknown.append({"where": run.where, "command": run.text})
        elif kind in ("runner", "test"):
            preds += _reach(run.argv, kind, at)
        else:  # a script that names a test but is not one, or a command this check does not model
            unknown.append({"where": run.where, "command": run.text})

    by_command: dict[str, list[str]] = {}
    for run in runs:
        if run.argv is not None and not run.problem and "-c" not in run.argv:
            by_command.setdefault(run.text, []).append(run.where)
    repeated = [{"command": command, "places": sorted(set(places))}
                for command, places in sorted(by_command.items()) if len(set(places)) >= 2]

    tests = _test_files(root)
    serial = None
    if test_runs and (not runner_runs or any(run.loop for run in test_runs)):
        offer, blocked = _offer(root, tests)
        serial = {"places": [run.where for run in test_runs], "in_loop": any(run.loop for run in test_runs),
                  "offer": offer, "offer_blocked_by": blocked}

    dead = [] if unknown else [{"file": rel, "looked_in": list(sources)}
                               for rel in tests if not any(p(rel) for p in preds)]
    return {"serial": serial, "repeated": repeated, "dead": dead, "unknown": unknown, "sources": sources}
