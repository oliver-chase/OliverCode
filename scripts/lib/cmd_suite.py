"""Launcher command `overlap`: `olivercode overlap REPO` lists the unittest tests that reach no code of their own (#1764).

The tests run in a temporary copy of REPO, one process for each test module, and `sys.monitoring` records the lines of the
copy each test reaches. Every Python process a test starts records too: a generated sitecustomize.py loads this file into it,
so the top level imports little and nothing outside the standard library.

A test is unjudged when it does not pass, reaches no measured line, starts a shell or another program that is neither Python
nor git, has git start one (a hook, a shell alias, a filter) or starts a Python process that cannot be traced. A candidate
is a judged test whose every line is also reached by a passing test that stays.

shortcut: only code run from inside the copy is measured, by the interpreter olivercode runs on. Match copied scripts by
content, or take an interpreter option, when a repo needs it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

RUN_DIR = "OLIVERCODE_OVERLAP"  # the folder one test module's processes write to
TOOL = 4  # a sys.monitoring tool id that coverage, profilers and debuggers leave free
FUNCTION_CODE = 1  # co_flags bit that module and class bodies lack
SKIP_DIRS = {"node_modules", "site-packages", "__pycache__"}
# git reports each child it starts to this file. These first words are git running itself.
GIT_TRACE = "GIT_TRACE2_EVENT"
GIT_OWN = {"git", "git-receive-pack", "git-upload-archive", "git-upload-pack"}

# The sitecustomize.py every traced process starts with. It then runs the one it shadows.
HOOK = """import os, sys
if "olivercode_overlap" not in sys.modules:
    import importlib.util
    spec = importlib.util.spec_from_file_location("olivercode_overlap", {source!r})
    module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.start({hook!r}, {root!r})
here = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if p != here]
mine = sys.modules.pop("sitecustomize")
try:
    import sitecustomize
except ImportError:
    sys.modules["sitecustomize"] = mine
"""
_enter = None  # set by start(): names the test that the lines reached from now on belong to


def _unwatched(program: str, argv: list[str], cwd, env) -> bool:
    """Whether the program may run a shell script unseen: all but git, which reports its children, and a traced Python."""
    path = program if os.sep in program else shutil.which(program, path=(env or os.environ).get("PATH"))
    try:
        with open(os.path.join(os.fsdecode(cwd or "."), path or program), "rb") as script:
            first = script.readline(200)
    except OSError:
        first = b""
    if first.startswith(b"#!"):  # a script is watched only when Python runs it
        return not any(os.path.basename(word).startswith(b"python") for word in first[2:].split())
    name = os.path.basename(program).lower()
    if not name.startswith("python"):
        return name != "git"
    for arg in argv[1:]:  # a Python started with -I, -E or -S skips the hook
        if not arg.startswith("-") or arg.startswith("--") or arg in ("-", "-c", "-m"):
            return False
        if set("IES") & set(arg[1:]):
            return True
    return False


def start(hook: str, root: str) -> None:
    """Trace this process into $OLIVERCODE_OVERLAP: one `test, file, line` row per line, and an empty file for a test that cannot be judged."""
    global _enter
    folder = os.environ.get(RUN_DIR)
    if not folder:
        return
    write, realpath = os.write, os.path.realpath  # bound now, so a test that patches os cannot reach the tracer
    try:
        with open(os.path.join(folder, "current"), encoding="ascii") as f:
            current = [f.read().strip()]
    except OSError:
        current = [""]
    log = os.open(os.path.join(folder, f"{os.getpid()}.log"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def record(name: str, line: int) -> None:
        try:
            write(log, f"{current[0]}\t{name}\t{line}\n".encode("utf-8", "surrogateescape"))
        except OSError:
            pass  # a test that closed every file descriptor must not fail because of the tracer

    monitoring = getattr(sys, "monitoring", None)
    if monitoring is None:  # a Python older than 3.12 that a test started
        record("", 0)
        return
    if monitoring.get_tool(TOOL):
        return
    names: dict[str, str] = {}

    def measured(filename: str) -> str:
        """The file's path in the copy, or "" for a file outside it, a test file or an installed package."""
        path = "" if filename.startswith("<") else realpath(filename)
        if not path.startswith(root + os.sep):
            return ""
        parts = path[len(root) + 1:].split(os.sep)
        if {"tests", "test", "site-packages"} & set(parts[:-1]) or parts[-1].startswith("test"):
            return ""
        return "/".join(parts)

    def line_reached(code, line):
        name = names.get(code.co_filename)
        if name is None:
            name = names[code.co_filename] = measured(code.co_filename)
        # Outside a test only import lines are kept: they run whichever tests stay.
        if name and (current[0] or not code.co_flags & FUNCTION_CODE):
            record(name, line)
        return monitoring.DISABLE

    def git_trace() -> str:
        return os.path.join(folder, f"{current[0]}.trace2")

    def enter(test: str) -> None:
        current[0] = test
        os.environ[GIT_TRACE] = git_trace()  # for a git started by os.exec or os.posix_spawn
        with open(os.path.join(folder, "current"), "w", encoding="ascii") as f:
            f.write(test)
        monitoring.restart_events()

    def audit(event, args):
        try:
            if event == "os.system":
                record("", 0)
            elif event in ("subprocess.Popen", "os.posix_spawn", "os.exec"):
                program = os.fsdecode(args[0])
                raw = args[1] if isinstance(args[1], (list, tuple)) else [args[1]]
                argv = [os.fsdecode(a) for a in raw]
                cwd, env = (args[2], args[3]) if event == "subprocess.Popen" else (None, args[2])
                if current[0] and _unwatched(program, argv, cwd, env):
                    record("", 0)
        except Exception:  # an audit hook that raises would stop the call the test made
            pass

    popen = subprocess.Popen.__init__

    def traced_popen(self, *args, **kwargs):
        """A test that builds its own environment still gets a traced child."""
        if len(args) < 11:  # env passed by position is left alone
            env = dict(os.environ if kwargs.get("env") is None else kwargs["env"])
            env.setdefault(RUN_DIR, folder)
            env[GIT_TRACE] = git_trace()  # replaces a copy of the environment taken during another test
            paths = [p for p in str(env.get("PYTHONPATH", "")).split(os.pathsep) if p]
            env["PYTHONPATH"] = os.pathsep.join(paths if hook in paths else [*paths, hook])
            kwargs["env"] = env
        popen(self, *args, **kwargs)

    subprocess.Popen.__init__ = traced_popen
    sys.addaudithook(audit)
    monitoring.use_tool_id(TOOL, "olivercode-overlap")
    monitoring.register_callback(TOOL, monitoring.events.LINE, line_reached)
    monitoring.set_events(TOOL, monitoring.events.LINE)
    _enter = enter


def run_module(top: str, module: str) -> None:
    """Run one test module in this process and write each test's name and whether it passed to result.json."""
    import importlib
    import json
    import unittest

    folder = os.environ[RUN_DIR]
    sys.path[0:1] = [top, os.getcwd()]
    loader = unittest.TestLoader()
    try:
        suite = loader.loadTestsFromModule(importlib.import_module(module))
    except unittest.SkipTest:
        suite = unittest.TestSuite()
    if loader.errors:
        sys.exit(loader.errors[0].strip().splitlines()[-1])

    def flat(item):
        for child in item:
            yield from flat(child) if isinstance(child, unittest.TestSuite) else [child]

    tests = list(flat(suite))
    numbers = {id(test): f"{os.path.basename(folder)}.{i}" for i, test in enumerate(tests)}
    passed = set()

    class Result(unittest.TestResult):
        def startTest(self, test):
            super().startTest(test)
            _enter(numbers.get(id(test), ""))

        def stopTest(self, test):
            _enter("")
            super().stopTest(test)

        def addSuccess(self, test):
            passed.add(id(test))

    rows = [(numbers[id(t)], t.id().removeprefix(module + "."), t) for t in tests]
    suite.run(Result())
    Path(folder, "result.json").write_text(json.dumps([[n, name, id(t) in passed] for n, name, t in rows]), encoding="utf-8")


def git_starts_another(row: str) -> bool:
    """Whether one line of git's event trace starts a hook, a shell alias or any program but git."""
    import json

    event = json.loads(row)
    return event.get("event") == "child_start" and (
        event.get("child_class") == "shell_alias" or event["argv"][0].split(" ")[0] not in GIT_OWN)


def find_modules(root: Path) -> list[tuple[str, str, str]]:
    """(file in the repo, import folder, module name) for each test*.py, found the way unittest names it."""
    found = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS
                         and not os.path.isfile(os.path.join(folder, d, "pyvenv.cfg")))
        for name in sorted(files):
            path = Path(folder, name)
            if not (name.startswith("test") and name.endswith(".py") and path.stem.isidentifier()):
                continue
            top, parts = path.parent, [path.stem]
            while top != root and (top / "__init__.py").is_file() and top.name.isidentifier():
                top, parts = top.parent, [top.name, *parts]
            found.append((path.relative_to(root).as_posix(), str(top), ".".join(parts)))
    return found


def copy_repo(repo: Path, copy: Path, env: dict) -> None:
    """The working tree, plus a git folder of its own when the repo has one, so no git call in a test reaches the repo."""
    shutil.copytree(repo, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    if not (repo / ".git").exists():
        return

    def git(*args):
        subprocess.run(["git", *args], env=env, check=True, capture_output=True, text=True)

    clone = copy.parent.with_name("clone")  # beside the folder of the copy, which has the repo's own name
    git("clone", "-q", "--no-local", "--no-checkout", str(repo), str(clone))
    shutil.move(clone / ".git", copy / ".git")
    git("-C", str(copy), "reset", "-q")
    git("-C", str(copy), "remote", "remove", "origin")


def run_tests(repo: Path, work: Path) -> list[dict]:
    """Every test of the repo's copy with its file, name, outcome and lines. Raises RuntimeError with the one line to print."""
    import json
    from concurrent.futures import ThreadPoolExecutor

    copy, hook, tmp = work / "copy" / repo.name, work / "hook", work / "tmp"
    copy.parent.mkdir()
    hook.mkdir()
    tmp.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # a git hook's GIT_DIR would aim at the repo
    try:
        copy_repo(repo, copy, env)
    except (OSError, shutil.Error, subprocess.CalledProcessError) as error:
        raise RuntimeError(f"Could not copy {repo}: {' '.join(str(getattr(error, 'stderr', '') or error).split())}") from error
    modules = find_modules(copy)
    (hook / "sitecustomize.py").write_text(HOOK.format(source=str(Path(__file__).resolve()), hook=str(hook), root=str(copy)),
                                           encoding="utf-8")
    env.update(PYTHONPATH=os.pathsep.join(filter(None, [str(hook), env.get("PYTHONPATH")])), TMPDIR=str(tmp))

    def run(job):
        number, (file, top, module) = job
        folder = work / str(number)
        folder.mkdir()
        with open(folder / "stderr", "wb") as errors:
            done = subprocess.run([sys.executable, "-c", "import sys, olivercode_overlap as o; o.run_module(*sys.argv[1:])", top, module],
                                  cwd=copy, env={**env, RUN_DIR: str(folder)}, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=errors)
        if done.returncode or not (folder / "result.json").is_file():
            said = (folder / "stderr").read_text(encoding="utf-8", errors="replace").strip().splitlines()
            return file, folder, said[-1] if said else f"exit {done.returncode}"
        return file, folder, json.loads((folder / "result.json").read_text(encoding="utf-8"))

    with ThreadPoolExecutor(os.cpu_count() or 1) as pool:
        runs = list(pool.map(run, enumerate(modules)))
    tests, reached, opaque, imported = [], {}, set(), set()
    for file, folder, rows in runs:
        if isinstance(rows, str):
            raise RuntimeError(f"The tests in {file} did not run, so nothing is listed: {rows}")
        tests += [{"key": key, "file": file, "name": name, "passed": passed} for key, name, passed in rows]
        for log in folder.glob("*.log"):
            for row in log.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
                key, name, line = row.split("\t")
                if not name:
                    opaque.add(key)
                elif key:
                    reached.setdefault(key, set()).add((name, line))
                else:
                    imported.add((name, line))
        for trace in folder.glob("*.trace2"):
            if any(map(git_starts_another, trace.read_text(encoding="utf-8", errors="replace").splitlines())):
                opaque.add(trace.stem)
    for test in tests:
        test["lines"] = reached.get(test["key"], set()) - imported
        test["opaque"] = test["key"] in opaque
    return tests


def classify(tests: list[dict]) -> tuple[list[tuple[dict, dict, int]], int, int]:
    """(each candidate with the staying test that shares most of its lines and how many, keep count, unjudged count)."""
    from collections import Counter

    judged = [t for t in tests if t["passed"] and t["lines"] and not t["opaque"]]
    reach = Counter(line for t in tests if t["passed"] for line in t["lines"])
    candidates = []
    # The smallest go first, so the larger test stays as the cover. A removal never leaves a line with no test.
    for test in sorted(judged, key=lambda t: (len(t["lines"]), t["file"], t["name"])):
        if all(reach[line] > 1 for line in test["lines"]):
            candidates.append(test)
            reach.subtract(test["lines"])
    removed = {t["key"] for t in candidates}
    staying = [t for t in tests if t["passed"] and t["key"] not in removed]
    listed = []
    for test in sorted(candidates, key=lambda t: (t["file"], t["name"])):
        cover = max(staying, key=lambda s: len(s["lines"] & test["lines"]))
        listed.append((test, cover, len(cover["lines"] & test["lines"])))
    return listed, len(judged) - len(listed), len(tests) - len(judged)


def command_overlap(repo: Path) -> int:
    import tempfile

    started = time.monotonic()
    repo = repo.resolve()
    with tempfile.TemporaryDirectory(prefix="olivercode-overlap-", ignore_cleanup_errors=True) as work:
        try:
            tests = run_tests(repo, Path(work).resolve())
        except RuntimeError as error:
            print(error)
            return 1
    if not tests:
        print(f"No unittest tests found in {repo}, so nothing is listed.")
        return 1
    listed, keep, unjudged = classify(tests)
    file = None
    for test, cover, shared in listed:
        if test["file"] != file:
            file = test["file"]
            print(file)
        total = len(test["lines"])
        how = "all of its lines" if shared == total else f"{shared} of its {total} lines, and other tests reach the rest"
        print(f"  {test['name']}: {cover['file']} {cover['name']} reaches {how}")
    if listed:
        print("A candidate may still assert something no other test asserts, so read both tests before you remove it.")
    print(f"{keep} keep, {len(listed)} candidate, {unjudged} unjudged, in {time.monotonic() - started:.1f} seconds.")
    return 0
