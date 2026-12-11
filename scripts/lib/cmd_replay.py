"""`olivercode replay`: rebuild a fixed set of past stories with the builders as they are now and score each, so a change to how they
work is judged by results.

Each story is built in a throwaway repository that holds the history up to its starting commit and whose origin no git transfer
reaches, so the builder cannot fetch the fix and nothing can land. The check of the result is the test files of the commit that fixed the story: they are written
over the build and must pass.
shortcut: the drain's pre-reader gates and the story's comments are left out of a replay, add them when a change to either needs judging."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from lib import agent_loop, backlog_setup, cmd_dispatch, cmd_land, failure_log, gitfiles, intake, land_gate, limits, model, placement
from lib.cli import flags, require_dir

USAGE = "Usage: olivercode replay REPO --cap DOLLARS [--set FILE]"

# OliverCode's own set: (story, starting commit, commit that fixed it). Each story was stopped, held or failed validation when first built,
# and its check fails on the starting commit and passes on the fix.
SET = (
    (2647, "1b90a427b2", "e4854ca4cd"), (2654, "70552df2b1", "daac8a8ae6"), (2663, "79486a677c", "048a81dfc0"),
    (2665, "048a81dfc0", "7a86f8fc3d"), (2730, "57fe844106", "19ba0a26cc"), (2732, "ce3a987464", "34d0a9b41c"),
    (2763, "f39087cd14", "3679c333de"), (2768, "4ba0e9949b", "43badc8d70"), (2769, "85a791103e", "636d1a1bbb"),
    (2774, "589b8308d8", "0a4e18d165"), (2775, "ced5919a38", "5733b07579"), (2780, "5733b07579", "97569bdec5"),
    (2783, "1ab434b9d8", "052d3cc628"), (2784, "cf027f317c", "1f67c43c82"), (2785, "052d3cc628", "0fe699235f"),
    (2786, "0fe699235f", "1fe97632c8"), (2789, "ed9e2de6f7", "7d01bcb8fd"), (2806, "7a86f8fc3d", "cf027f317c"),
    (2810, "34d0a9b41c", "90566e5cb2"), (2824, "e22ec5bab9", "93ebe091d5"),
)


def check_result(repo: Path, tree: Path, start: str, fix: str) -> bool:
    """True when every test file the fix added or changed passes once written over the built tree.
    shortcut: Python unittest files alone, add a command to the row when a repo's tests need another runner."""
    changed = gitfiles.out(repo, "diff", "--no-renames", "--name-only", "--diff-filter=AM", start, fix).split("\n")
    tests = [p for p in changed if limits.TEST_FILE.search(p)]
    for path in tests:
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_bytes(subprocess.run(["git", "-C", str(repo), "show", f"{fix}:{path}"], capture_output=True, check=True).stdout)
    collected = [Path(p) for p in tests if land_gate.COLLECTED.search(p)]
    for path in collected:
        try:
            ran = subprocess.run([sys.executable, "-m", "unittest", "-b", path.stem], cwd=tree / path.parent,
                                 capture_output=True, timeout=agent_loop.VALIDATE_TIMEOUT)
        except subprocess.TimeoutExpired:
            return False
        if ran.returncode:
            return False
    return bool(collected)  # a fix with no test checks nothing


def start_tree(repo: Path, tree: Path, n: int, start: str) -> str:
    """Make `tree` a repository of its own holding `start` as its default branch, and return that branch as `origin/NAME`.
    It names the repo's origin, which tests and tools read to tell whose checkout this is, with every transfer protocol off.
    Raises RuntimeError when git cannot."""
    full = gitfiles.out(repo, "rev-parse", "--verify", f"{start}^{{commit}}").strip()  # a fetch takes no short name
    if not full:
        raise RuntimeError(f"{repo} holds no commit {start}")
    base = f"origin/{agent_loop.default_branch(repo)}"
    url = gitfiles.out(repo, "config", "--get", "remote.origin.url").strip()
    for args in (("init", "-q"), ("fetch", "-q", "--no-tags", str(repo), full),
                 ("remote", "add", "origin", url), ("config", "protocol.allow", "never"),
                 ("update-ref", f"refs/remotes/{base}", "FETCH_HEAD"),
                 ("symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/{base}"),
                 ("checkout", "-q", "-b", f"replay/{n}", "FETCH_HEAD")):
        ran = gitfiles.run(tree, *args)
        if ran.returncode:
            raise RuntimeError(f"git {args[0]} failed: {ran.stderr.strip()}")
    if problems := cmd_land.prepare_worktree(tree, repo):
        raise RuntimeError("; ".join(problems))
    return base


def read_story(repo: Path, n: int) -> dict:
    """The story as the builders take it: number, title, body and label names. Raises RuntimeError when it cannot be read."""
    if not (origin := backlog_setup.origin_owner_name(repo)):
        raise RuntimeError("the repo has no GitHub origin, so the story cannot be read")
    done = intake.gh_api([f"repos/{origin[0]}/{origin[1]}/issues/{n}"])
    if done.returncode:
        raise RuntimeError(f"the story could not be read: {done.stderr.strip()}")
    issue = json.loads(done.stdout)
    return {"number": n, "title": issue["title"], "body": issue.get("body") or "", "labels": [l["name"] for l in issue["labels"]]}


def tests_in(source: str) -> set[str]:
    return {name for name in (land_gate.test_functions(source) or {}) if name.split("::")[-1].startswith("test")}


def measure(tree: Path, start: str) -> dict:
    """The lines the build's commits added and removed, and the test functions they added."""
    rows = [r.split("\t") for r in gitfiles.out(tree, "diff", "--numstat", "--no-renames", start, "HEAD").splitlines()]
    tests = sum(len(tests_in(gitfiles.out(tree, "show", f"HEAD:{path}")) - tests_in(gitfiles.out(tree, "show", f"{start}:{path}")))
                for added, _, path in rows if land_gate.COLLECTED.search(path))
    return {"added": sum(int(r[0]) for r in rows if r[0] != "-"), "removed": sum(int(r[1]) for r in rows if r[1] != "-"), "tests": tests}


def replay_story(repo: Path, n: int, start: str, fix: str, cap: float, costs: list[float]) -> dict | str:
    """Build one story from `start` and score it, adding each reply's cost to `costs` and making no further model call once they reach `cap`.
    Returns the score, or why the story was not scored: 'cap', or a sentence."""
    session = f"replay-{n}-{uuid.uuid4().hex[:8]}"  # a name with no run-log history, which would raise the model the build starts on
    cut, reported, earlier = [], {}, sum(costs)

    def run(*args, **kwargs):
        if sum(costs) >= cap:
            cut.append(True)
            raise model.ModelError("the replay's spend cap is reached")
        reply = model.run_cli(*args, **kwargs)
        # counted here because SPEND leaves a failed reader's cost out; a resumed session reports its total, earlier calls too
        total, before = reply.get("cost_usd") or 0.0, reported.get(kwargs.get("resume"), 0.0)
        costs.append(total - before if total >= before else total)
        reported[reply.get("session_id")] = total
        return reply

    def check(cwd):
        code, tail = agent_loop.validate_code(cwd, tests=cmd_land.validate_tests(cwd, base))
        return code == 0, tail

    folder = placement.config().worktrees
    folder.mkdir(parents=True, exist_ok=True)
    tree = Path(tempfile.mkdtemp(prefix=f"{repo.name}-replay-", dir=folder))
    try:
        issue = read_story(repo, n)
        base = start_tree(repo, tree, n, start)
        body = issue["body"]
        builder, _reader, why = intake.models(issue, session)
        review = agent_loop.review_mode(intake.size_of(issue), issue["labels"], intake.files_area(body), intake.priority_of(issue), intake.is_rewrite(body))
        brief = cmd_dispatch.headless_brief(n, issue, cmd_dispatch.file_excerpts(body, tree))
        out = agent_loop.run_loop(brief, tree, session, model_name=builder, why=why, run=run, check=check, review_mode=review,
                                  rewrite=intake.is_rewrite(body))
        if cut:
            return "cap"
        # no tokens is a builder that never answered, such as a missing or signed-out CLI, and no result to score
        if out.get("usage_limit") or out.get("reader_failed") or out.get("fatal") or not out["tokens"]:
            return out["reason"]
        counted = measure(tree, start)  # before the check writes the fix's tests over the build
        passed = out["done"] and check_result(repo, tree, start, fix)
        return {"story": n, "passed": passed, **counted, "cost": round(sum(costs) - earlier, 4)}
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        return str(exc)
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def totals(rows: list[dict]) -> str:
    added, removed, tests = (sum(r[k] for r in rows) for k in ("added", "removed", "tests"))
    return (f"passed {sum(r['passed'] for r in rows)} of {len(rows)}, lines +{added} -{removed}, tests added {tests}, "
            f"cost ${sum(r['cost'] for r in rows):.2f}")


def report(rows: list[dict], last: dict) -> str:
    """This run's totals, and beside the last run's those of the stories both scored, so a run the cap cut short compares like with like."""
    lines = [f"Scored {len(rows)}: {totals(rows)}."]
    before = {r["story"]: r for r in last.get("rows", [])}
    both = [r for r in rows if r["story"] in before]
    if both:
        lines += [f"On the {len(both)} also scored on {last['at']}:",
                  f"  last run: {totals([before[r['story']] for r in both])}",
                  f"  this run: {totals(both)}"]
    else:
        lines.append("No last run scored these stories, so there is nothing to compare with.")
    return "\n".join(lines)


def replay(repo: Path, stories: list, cap: float) -> int:
    rows, costs = [], []
    for n, start, fix in stories:
        if sum(costs) >= cap:
            print(f"Stopped: the spend cap of ${cap:.2f} is reached.")
            break
        got = replay_story(repo, int(n), start, fix, cap, costs)
        if isinstance(got, dict):
            rows.append(got)
            print(f"#{n}: {'pass' if got['passed'] else 'fail'}, lines +{got['added']} -{got['removed']}, "
                  f"tests added {got['tests']}, cost ${got['cost']:.2f}", flush=True)
        elif got == "cap":
            print(f"Stopped: the spend cap of ${cap:.2f} was reached during #{n}, which is not scored.")
            break
        else:
            print(f"#{n}: not scored: {got}", flush=True)
            if got.startswith(agent_loop.USAGE_LIMIT_REASON):
                break
    saved = failure_log.home() / f"replay-{repo.name}.json"
    print(f"Spent ${sum(costs):.2f} of the ${cap:.2f} cap on {len(stories)} stories.")
    if not rows:
        print("No story was scored, so the last run is kept.")
        return 1
    print(report(rows, failure_log.read_json(saved)))
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(json.dumps({"at": failure_log.stamp(), "rows": rows}))
    return 0


def command_replay(argv: list[str]) -> int:
    parsed = flags(argv, {"--cap", "--set"})
    try:
        values, (path,) = parsed
        cap = float(values["--cap"])
        if not (math.isfinite(cap) and cap > 0):
            raise ValueError
    except (TypeError, ValueError, KeyError):
        print(USAGE)
        return 1
    repo = Path(path).expanduser().resolve()
    if not require_dir(repo):
        return 1
    if "--set" in values:
        try:
            stories = [(int(n), str(start), str(fix)) for n, start, fix in json.loads(Path(values["--set"]).read_text(encoding="utf-8"))]
        except (OSError, ValueError, TypeError) as exc:
            print(f"Error: --set needs a JSON list of [story, starting commit, fix commit]: {exc}")
            return 1
    elif agent_loop.is_engine_repo(repo):
        stories = SET
    else:
        print("Error: the built-in set is OliverCode's own. Name this repo's with --set FILE, a JSON list of [story, starting commit, fix commit].")
        return 1
    return replay(repo, stories, cap)
