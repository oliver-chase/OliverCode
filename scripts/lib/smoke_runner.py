#!/usr/bin/env python3
"""A repo's test run: every tests/test_*.py module and every skills/*/scripts/test_*.py module, each in its own process (#757).

OliverCode keeps this file at scripts/lib/smoke_runner.py. `olivercode bootstrap` copies it to a repo's scripts/smoke_runner.py and
`olivercode sync-hooks` keeps that copy the same (#1610), so it imports the standard library only.

    smoke_runner.py [REPO_ROOT [FOLDER...]]

Named FOLDERs (relative to REPO_ROOT) replace the default tests/ and skills/*/scripts/ folders; each module in them runs and is
named by its folder path, so two modules of the same name in two folders keep their own log and timing. A run that finds no
module, or a named folder with none, exits 1 and says where it looked. A module still running after HANG_SECONDS is named with its
running time, and again every HANG_SECONDS; it is left running.

Each module runs as `python3 -m unittest -b MODULE` from its own folder, several at a time (OLIVERCODE_VALIDATE_JOBS, default the
machine's core count), largest file first so the slowest modules start first. -b buffers a module's output and this runner replays
it only for a failing module: several tests exercise paths that print "[FAIL]" or "Error:" by design, and unbuffered, a green run
read like a broken build. A module that would run longer than an even share of the work (by the seconds the last run recorded in
$OLIVERCODE_HOME/validate-timings-REPO.json, one file per repository, or its test count when none are recorded) is split into up to
MAX_CHUNKS processes by test id, so the longest module no longer sets the length of the gate. Exit 0 when every module passes, 1 otherwise. OLIVERCODE_VALIDATE_TIMES=1 also prints the ten slowest
modules, which is where to look when the smoke gate slows down. Each module's TMPDIR, TMP and TEMP name one folder inside the run's own temp folder, which is removed when the run ends, so a test that leaves a temp folder leaves nothing behind (#1616).
Every full validation includes tests/test_drain_canary.py, the end-to-end drain test, because it is one of the tests/test_*.py modules (#1273).
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path


MAX_CHUNKS = 6
HANG_SECONDS = 120  # a module still running after this long is named, and again every HANG_SECONDS
HERE = Path(__file__).resolve().parent
ROOT = (HERE.parent if HERE.name == "lib" else HERE).parent  # the repo that holds this file, as scripts/lib/ or as scripts/
LISTER = ("import sys, unittest\n"
          "def walk(s):\n"
          "    for t in s:\n"
          "        yield from walk(t) if isinstance(t, unittest.TestSuite) else [t.id()]\n"
          "print('\\n'.join(walk(unittest.defaultTestLoader.loadTestsFromName(sys.argv[1]))))\n")


def timings_file(root: Path = ROOT) -> Path:
    """One file for each repository: every worktree of a repo shares it, and two repos never do."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_COMMON_DIR")}  # a git hook sets these for its own repo
    done = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                          text=True, env=env)
    common = Path(done.stdout.strip()) if done.returncode == 0 else root.resolve()
    repo = common.parent if common.name == ".git" else common
    name = f"validate-timings-{repo.name}-{hashlib.sha256(os.fsencode(repo)).hexdigest()[:8]}.json"
    return Path(os.environ.get("OLIVERCODE_HOME") or Path.home() / ".olivercode") / name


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


def jobs() -> int:
    try:
        n = int(os.environ.get("OLIVERCODE_VALIDATE_JOBS", ""))
        if n >= 1:
            return n
    except ValueError:
        pass
    return os.cpu_count() or 4


def modules(root: Path, folders: list[Path] | None = None) -> list[tuple[str, Path, str]]:
    """(name, folder, module) for every test module, largest source first: the named folders when there are any, else the defaults."""
    if folders:
        found = [("-".join([*Path(os.path.relpath(folder, root)).parts, p.stem]), folder, p.stem)
                 for folder in folders for p in sorted(folder.glob("test_*.py"))]
    else:
        found = [(p.stem, p.parent, p.stem) for p in sorted((root / "tests").glob("test_*.py"))]
        found += [(f"{p.parent.parent.name}-{p.stem}", p.parent, p.stem) for p in sorted(root.glob("skills/*/scripts/test_*.py"))]
    return sorted(found, key=lambda m: -(m[1] / f"{m[2]}.py").stat().st_size)


def run(root: Path, out=sys.stdout, folders: list[Path] | None = None) -> int:
    mods = modules(root, folders)
    empty = [f for f in folders or [] if not any(f.glob("test_*.py"))]
    if empty or not mods:
        where = empty or [root / "tests", root / "skills" / "*" / "scripts"]
        print(f"  No test module found in {', '.join(str(p) for p in where)}", file=out)
        return 1
    with tempfile.TemporaryDirectory(prefix="olivercode-smoke-") as tmp:
        log_dir = Path(tmp)
        scratch = log_dir / "scratch"  # every module's temp files land here, so the run's removal takes them too (#1616)
        scratch.mkdir()
        units = plan(mods, load_timings(root), jobs())
        started: dict[str, float] = {}

        def one(unit):
            name, module, folder, ids = unit
            began = time.monotonic()
            started[name] = began
            with open(log_dir / f"{name}.log", "w", encoding="utf-8") as log:
                # No module sees this machine's global git settings, such as a global core.hooksPath (#1283).
                env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch)}
                code = subprocess.run([sys.executable, "-m", "unittest", "-b", *(ids or [module])], cwd=folder, stdout=log,
                                      stderr=subprocess.STDOUT, env=env).returncode
            return name, code, time.monotonic() - began

        with ThreadPoolExecutor(max_workers=jobs()) as pool:
            futures = {pool.submit(one, unit): unit[0] for unit in units}
            waiting, reported = set(futures), {}
            while waiting:
                _, waiting = wait(waiting, timeout=1.0)
                now = time.monotonic()
                for future in waiting:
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
        save_timings(spent, root)
        print(f"  Ran {ran} tests across {len(mods)} modules, all passed", file=out)
    return 0


def main(argv: list[str]) -> int:
    root = Path(argv[0]) if argv else ROOT
    return run(root, folders=[root / a for a in argv[1:]] or None)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
