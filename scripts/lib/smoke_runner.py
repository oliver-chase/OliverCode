#!/usr/bin/env python3
"""A repo's test run: every tests/test_*.py module and every skills/*/scripts/test_*.py module, each in its own process (#757).

OliverCode keeps this file at scripts/lib/smoke_runner.py. A repo that holds scripts/smoke_runner.py gets this file's current copy from
`olivercode sync-hooks` (#1610), so it imports the standard library only.

    smoke_runner.py [REPO_ROOT [FOLDER_OR_FILE...]]

Named FOLDERs (relative to REPO_ROOT) replace the default tests/ and skills/*/scripts/ folders; each module in them runs and is
named by its folder path, so two modules of the same name in two folders keep their own log and timing. A named test_*.py file
runs alone, under its default name when it is in a default folder. A run that names a file can also import from REPO_ROOT, and it
keeps the recorded timings of the modules it did not run. A run that finds no module, or a named path with none, exits 1 and says
where it looked. A module still running after HANG_SECONDS is named with its
running time, and again every HANG_SECONDS; it is left running.

Each module runs as `python3 -m unittest -b MODULE` from its own folder, several at a time, largest file first so the slowest
modules start first. OLIVERCODE_VALIDATE_JOBS sets how many. Unset, it is the core count less the larger of the processes other validations
hold and the one-minute load outside OliverCode's tests (read once, at the start), and bounded by
the memory in whole GB over PROCESS_GB, one process's peak. With no other validation, it is never
under 2 on more than one core. A failed memory read leaves the core count. Each unit holds a locked
file in $OLIVERCODE_HOME/validate-slots, which gates use too, so a runner takes what is left or
waits, landings first, and counts again while units wait. A number the user set stays all run.

-b buffers a module's output and this runner replays it only for a failing module: several tests exercise paths that print "[FAIL]"
or "Error:" by design, and unbuffered, a green run read like a broken build. A module that would run longer than an even share of the work (by the seconds the last run recorded in
$OLIVERCODE_HOME/validate-timings-NAME-HASH.json, one file per repository, or its test count when none are recorded) is split into up to
MAX_CHUNKS processes by test id, with the share worked out for the most processes the computer could give the run, so the longest module no longer sets the length of the gate. Exit 0 when every module passes, 1 otherwise. OLIVERCODE_VALIDATE_TIMES=1 also prints the ten slowest
modules, which is where to look when the smoke gate slows down. Each module's TMPDIR, TMP and TEMP name one folder inside the run's own temp folder, which is removed when the run ends, so a test that leaves a temp folder leaves nothing behind (#1616).
Every full validation includes tests/test_drain_canary.py, the end-to-end drain test, because it is one of the tests/test_*.py modules (#1273).
"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path


MAX_CHUNKS = 6
LENT = "OLIVERCODE_SLOT_LENT"  # slot folder, for what a slot's holder starts
PROCESS_GB = 0.5  # measured peak of one test process with its children: 0.10 GB on 29 Nov 2026, floored at 0.5 GB (docs/GATES.md)
HANG_SECONDS = 120  # a module still running after this long is named, and again every HANG_SECONDS
RUNNER = re.compile(r"\S*[Pp]ython[\d.]*( -\S+)* (\S*/)?(smoke_runner|validate_gates)\.py( |$)")
HERE = Path(__file__).resolve().parent
ROOT = (HERE.parent if HERE.name == "lib" else HERE).parent  # the repo that holds this file, as scripts/lib/ or as scripts/
LISTER = ("import sys, unittest\n"
          "def walk(s):\n"
          "    for t in s:\n"
          "        yield from walk(t) if isinstance(t, unittest.TestSuite) else [t.id()]\n"
          "print('\\n'.join(walk(unittest.defaultTestLoader.loadTestsFromName(sys.argv[1]))))\n")


def home() -> Path:
    return Path(os.environ.get("OLIVERCODE_HOME") or Path.home() / ".olivercode")


def timings_file(root: Path = ROOT) -> Path:
    """One file for each repository: every worktree of a repo shares it, and two repos never do."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_COMMON_DIR")}  # a git hook sets these for its own repo
    done = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                          text=True, env=env)
    common = Path(done.stdout.strip()) if done.returncode == 0 else root.resolve()
    repo = common.parent if common.name == ".git" else common
    name = f"validate-timings-{repo.name}-{hashlib.sha256(os.fsencode(repo)).hexdigest()[:8]}.json"
    return home() / name


def load_timings(root: Path = ROOT) -> dict[str, float]:
    """Seconds per module from the last run. A missing file is a first run (no timings); a damaged one is ignored and named."""
    path = timings_file(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {k: float(v) for k, v in data.items() if float(v) >= 0}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError):
        print(f"smoke: {path} is damaged, so this run splits modules by test count and rewrites it", file=sys.stderr)
        return {}


def save_timings(seconds: dict[str, float], root: Path = ROOT) -> None:
    path = timings_file(root)
    try:  # the home is OliverCode's own folder, so a run never creates it: with none, the write fails and nothing is saved
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: round(v, 1) for k, v in sorted(seconds.items())}), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass  # timings only tune the split, so a read-only home loses nothing


def test_count(path: Path) -> int:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return 1
    return sum(1 for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"))


def test_ids(folder: Path, module: str) -> list[str]:
    done = subprocess.run([sys.executable, "-c", LISTER, module], cwd=folder, capture_output=True, text=True)
    return [line for line in done.stdout.split("\n") if line] if done.returncode == 0 else []


def plan(mods: list[tuple[str, Path, str]], timings: dict[str, float], workers: int) -> list[tuple[str, str, Path, list[str]]]:
    """Work units (log name, module, folder, test ids to run or [] for the whole module), heaviest first."""
    counts = {name: test_count(folder / f"{module}.py") for name, folder, module in mods}
    known = [(timings[n], counts[n]) for n, _, _ in mods if n in timings and counts[n]]
    per_test = (sum(t for t, _ in known) / max(1, sum(c for _, c in known))) if known else 1.0
    weight = {n: timings.get(n, counts[n] * per_test) for n, _, _ in mods}
    share = sum(weight.values()) / max(1, workers)
    units = []
    for name, folder, module in mods:
        chunks = min(MAX_CHUNKS, counts[name], -int(-weight[name] // share)) if share > 0 and weight[name] > share else 1
        ids = test_ids(folder, module) if chunks > 1 else []
        if len(ids) < 2:
            units.append((weight[name], name, module, folder, []))
            continue
        chunks = min(chunks, len(ids))
        for k in range(chunks):
            units.append((weight[name] / chunks, f"{name}#{k + 1}", module, folder, ids[k::chunks]))
    return [u[1:] for u in sorted(units, key=lambda u: -u[0])]


def asked() -> int:
    """The number OLIVERCODE_VALIDATE_JOBS holds when it is 1 or more, else 0."""
    try:
        return max(0, int(os.environ.get("OLIVERCODE_VALIDATE_JOBS", "")))
    except ValueError:
        return 0


def available_gb() -> int | None:
    """Whole GB of memory available to new processes, or None when it cannot be read."""
    try:
        if sys.platform == "darwin":
            done = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level", "hw.memsize"], capture_output=True, text=True,
                                  check=True, timeout=10)
            percent, total = (int(v) for v in done.stdout.split())
            return total * percent // 100 // 2**30
        found = re.search(r"^MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_text(encoding="utf-8"), re.M)
        return int(found.group(1)) // 2**20 if found else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def own_cores() -> float:
    """Cores of each runner or gate process and all under it, 0 when ps fails.
    shortcut: an ended process stays in the load a minute, upgrade when that narrows runs."""
    def ours(pid):
        while pid in table and not RUNNER.match(table[pid][2]):
            pid = table[pid][0]
        return pid in table
    try:
        out = subprocess.check_output(["ps", "-A", "-ww", "-o", "pid=,ppid=,pcpu=,command="],
                                      timeout=10, text=True, errors="replace")
        table = {r[0]: r[1:] for r in (x.split(None, 3) for x in out.splitlines()) if len(r) > 3}
        return sum(float(cpu) for pid, (_, cpu, _) in table.items() if ours(pid)) / 100
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def busy_cores() -> int:
    """Whole cores of load less own_cores(), rounded down; 0 when the load cannot be read."""
    try:
        return max(0, int(os.getloadavg()[0] - own_cores()))
    except OSError:
        return 0


def jobs(others: int = 0, read=None, busy: int | None = None) -> int:
    """Test processes a run may hold: OLIVERCODE_VALIDATE_JOBS, else the cores less the more of
    `others` runs' and the `busy` load's (at most half), bounded by memory GB (`read`) / PROCESS_GB.
    At least 1, 2 with no others on 2+ cores, and 0 when the others hold every core."""
    if asked():
        return asked()
    cores = os.cpu_count() or 4
    if others >= cores:
        return 0
    free = (read or available_gb)()
    load = busy_cores() if busy is None else busy
    cap = cores - max(others, min(load, cores - cores // 2))  # the cores, never the memory reading
    bound = cap if free is None else min(cap, int(free // PROCESS_GB))
    return max(1, bound) if others else max(bound, min(2, cores))


@contextlib.contextmanager
def claiming():
    """The slot folder, while no other runner can count or take a slot. OSError when there is no OliverCode home to write."""
    folder = home() / "validate-slots"
    folder.mkdir(exist_ok=True)  # never its parents: a run creates no home
    with open(folder / "claim.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield folder


def lock_slot(path: Path):
    """The open, locked slot file, or None when a live runner holds it. The lock goes with its process, killed or not."""
    handle = open(path, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def held(folder: Path) -> int:
    count = 0
    for path in folder.glob("slot-*"):
        handle = lock_slot(path)
        if handle:
            handle.close()
        else:
            count += 1
    return count


def bounded() -> bool:
    """True when memory, the load or another validation would now give a runner fewer than one process per core."""
    if asked():
        return False
    try:
        with claiming() as folder:
            others = held(folder)
    except OSError:
        others = 0
    return jobs(others) < (os.cpu_count() or 4)


def lending() -> dict[str, str]:
    return {**os.environ, LENT: str(home() / "validate-slots")}


class Share:
    """The slots one run holds, None with no home. A landing (a validation turn) goes first."""

    def __init__(self):
        self.lent = os.environ.get(LENT) == str(home() / "validate-slots")
        self.slots, self.others, self.limit, self.memory = [None] * self.lent, 0, 0, 0
        self.landing = bool(os.environ.get("OLIVERCODE_VALIDATION_TURN"))
        self.waiting, self.yielded = None, False  # the landing's lock, and whether one made us wait
        self.busy = busy_cores()  # read once, so this run's own processes never shrink its count while it runs

    def available(self) -> int | None:
        """The GB this run's processes and new ones may take together. Available memory already lacks what the run's own processes
        use, so they are added back, and only up to the figure before: nothing but a higher reading raises it."""
        free = available_gb()
        if free is None:
            return None
        self.memory = max(free, min(self.memory, free + len(self.slots) * PROCESS_GB))
        return self.memory

    def fill(self, wanted: int | None = None) -> None:
        """Take slots until the run holds what a run starting now would take, and no more than `wanted`."""
        self.limit = 0
        try:
            with claiming() as folder:
                mine = sum(1 for slot in self.slots if slot)
                self.others = max(0, held(folder) - mine - self.lent)
                self.limit = jobs(self.others, self.available, self.busy)
                if self.waiting:
                    self.waiting.close()
                free = None if self.landing or asked() else lock_slot(folder / "landing-waits")
                self.yielded = not (self.landing or asked() or free)
                if free:
                    free.close()
                if self.yielded:
                    self.limit = min(self.limit, len(self.slots))
                number = 0
                while len(self.slots) < min(self.limit, wanted or self.limit):
                    handle = lock_slot(folder / f"slot-{number}")
                    if handle:
                        self.slots.append(handle)
                    number += 1
                short = len(self.slots) < (wanted or os.cpu_count() or 4)
                if self.landing and self.others and short:
                    self.waiting = open(folder / "landing-waits", "a")
                    fcntl.flock(self.waiting, fcntl.LOCK_SH)
        except OSError:
            self.limit = self.limit or jobs(self.others, self.available, self.busy)
            self.slots += [None] * (min(self.limit, wanted or self.limit) - len(self.slots))

    def give(self, keep: int) -> None:
        """Free every slot past the first `keep`; a lent one is its lender's to free."""
        while len(self.slots) > max(keep, self.lent):
            slot = self.slots.pop()
            if slot:
                slot.close()

    def line(self) -> str:
        room = (os.cpu_count() or 4) - max(self.others, self.busy)  # what the cores leave, before memory
        why = ("OLIVERCODE_VALIDATE_JOBS" if asked() else "a waiting landing" if self.yielded
               else "available memory" if self.limit < room
               else "the one-minute load" if self.busy > self.others else "what other validations leave" if self.others
               else "the core count")
        return f"  Test processes at once: {self.limit}, set by {why}"


@contextlib.contextmanager
def share():
    """Yield this run's Share, holding the slots it starts with. Every slot it still holds is freed when the block ends."""
    mine = Share()
    try:
        mine.fill()
        yield mine
    finally:
        mine.give(0)
        if mine.waiting:
            mine.waiting.close()


def tests_in(path: Path) -> list[Path]:
    """The test modules a named path holds: a test_*.py file itself, or a folder's test_*.py files."""
    if path.is_file():
        return [path] if path.match("test_*.py") else []
    return sorted(path.glob("test_*.py"))


def modules(root: Path, folders: list[Path] | None = None) -> list[tuple[str, Path, str]]:
    """(name, folder, module) for every test module, largest source first: those of the named folders and files when there are any,
    else the defaults."""
    default = [(p.stem, p) for p in sorted((root / "tests").glob("test_*.py"))]
    default += [(f"{p.parent.parent.name}-{p.stem}", p) for p in sorted(root.glob("skills/*/scripts/test_*.py"))]
    if folders:
        names, named = {p.resolve(): name for name, p in default}, {}
        for path in folders:
            for p in tests_in(path):
                parts = Path(os.path.relpath(p.parent, root)).parts
                name = "-".join([*parts, p.stem])
                if path.is_file():  # a file at the root must not take the name of the same module in tests/
                    name = names.get(p.resolve(), name if parts else f"root-{name}")
                named.setdefault(p.resolve(), (name, p.parent, p.stem))  # a file named twice runs once
        found = list(named.values())
    else:
        found = [(name, p.parent, p.stem) for name, p in default]
    return sorted(found, key=lambda m: -(m[1] / f"{m[2]}.py").stat().st_size)


def run(root: Path, out=sys.stdout, folders: list[Path] | None = None) -> int:
    mods = modules(root, folders)
    empty = [f for f in folders or [] if not tests_in(f)]
    if empty or not mods:
        where = empty or [root / "tests", root / "skills" / "*" / "scripts"]
        print(f"  No test module found in {', '.join(str(p) for p in where)}", file=out)
        return 1
    with share() as mine, tempfile.TemporaryDirectory(prefix="olivercode-smoke-") as tmp:
        print(mine.line(), file=out, flush=True)
        log_dir = Path(tmp)
        scratch = log_dir / "scratch"  # every module's temp files land here, so the run's removal takes them too (#1616)
        scratch.mkdir()
        most = asked() or os.cpu_count() or 4  # the number can rise during the run, so the split and the pool allow for the largest
        units = plan(mods, load_timings(root), most)
        started: dict[str, float] = {}

        def one(unit):
            name, module, folder, ids = unit
            began = time.monotonic()
            started[name] = began
            with open(log_dir / f"{name}.log", "w", encoding="utf-8") as log:
                # No module sees this machine's global git settings, such as a global core.hooksPath (#1283).
                env = {**lending(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                       "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch)}
                code = subprocess.run([sys.executable, "-m", "unittest", "-b", *(ids or [module])], cwd=folder, stdout=log,
                                      stderr=subprocess.STDOUT, env=env).returncode
            return name, code, time.monotonic() - began

        with ThreadPoolExecutor(max_workers=most) as pool:
            futures, running, reported, said = {}, set(), {}, mine.limit
            queue = list(units)
            while queue or running:
                if queue and len(running) < most:
                    mine.fill(len(running) + len(queue))
                    if mine.limit > said:
                        said = mine.limit
                        print(mine.line(), file=out, flush=True)
                    while queue and len(running) < len(mine.slots):
                        unit = queue.pop(0)
                        future = pool.submit(one, unit)
                        futures[future] = unit[0]
                        running.add(future)
                    mine.give(len(running))  # a run with fewer units than it may start holds no spare slot
                if not running:
                    time.sleep(1.0)  # every slot is taken, and wait() returns at once on nothing
                _, running = wait(running, timeout=1.0, return_when=FIRST_COMPLETED)
                mine.give(len(running))
                now = time.monotonic()
                for future in running:
                    name = futures[future]
                    ran_for = now - started.get(name, now)
                    if ran_for >= HANG_SECONDS * (reported.get(name, 0) + 1):
                        reported[name] = reported.get(name, 0) + 1
                        print(f"  {name} has run for {ran_for:.0f}s and is still running", file=out, flush=True)
            results = [f.result() for f in futures]
        if os.environ.get("OLIVERCODE_VALIDATE_TIMES"):
            print("  slowest units: " + ", ".join(f"{n} {t:.0f}s" for n, _, t in sorted(results, key=lambda r: -r[2])[:10]), file=out)
        ran = 0
        for name, _, _ in results:
            m = re.search(r"^Ran (\d+) test", (log_dir / f"{name}.log").read_text(encoding="utf-8", errors="replace"), re.M)
            ran += int(m.group(1)) if m else 0
        failed = sorted(name for name, code, _ in results if code)
        if failed:
            for name in failed:
                print(f"--- {name} ---", file=out)
                print((log_dir / f"{name}.log").read_text(encoding="utf-8", errors="replace"), end="", file=out)
            print(f"  Ran {ran} tests across {len(mods)} modules, {len(failed)} failed: {', '.join(failed)}", file=out)
            print("=== validate: python smoke tests FAILED ===", file=out)
            return 1
        spent: dict[str, float] = {}
        for name, _, took in results:
            spent[name.split("#")[0]] = spent.get(name.split("#")[0], 0.0) + took
        if any(f.is_file() for f in folders or []):
            spent = {**load_timings(root), **spent}
        save_timings(spent, root)
        print(f"  Ran {ran} tests across {len(mods)} modules, all passed", file=out)
    return 0


def main(argv: list[str]) -> int:
    root = Path(argv[0]) if argv else ROOT
    named = [root / a for a in argv[1:]]
    if any(p.is_file() for p in named):  # as `python3 -m unittest FILE` at the root, so a test imports the repo's code
        os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(root.resolve()), os.environ.get("PYTHONPATH")]))
    before = load_timings(root)
    code = run(root, folders=named or None)
    if code == 0:  # the closing line: the three slowest modules beside their earlier seconds
        now = load_timings(root)
        scope = {p.stem for p in named if p.is_file()}  # a run that names files reports only those
        slow = sorted((n for n in now if not scope or n in scope), key=lambda n: -now[n])[:3]
        parts = [f"{n} {now[n]:.0f}s" + (f" ({before[n]:.0f}s earlier)" if n in before else "")
                 for n in slow]
        print("  slowest " + ", ".join(parts))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
