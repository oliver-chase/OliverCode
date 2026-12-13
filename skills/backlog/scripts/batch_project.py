#!/usr/bin/env python3
"""Queue Project field changes and send them as aliased GraphQL mutations.

The input is JSON: {"issues": [{"number": 42, "fields": {"status": "Ready"}}]}.
Several callers append to ~/.olivercode/gh-project-queue.json under one lock; the caller that
can run drains compatible work in one add mutation and update chunks of fifteen. The gh-replay job calls
replay() once a hold ends and sends the queued writes, so no one reruns this script.
Exits 0 (queued or applied with no drops), 1 (rate-limited or dropped), 2 (invalid input).
A field the input leaves blank takes the value its issue's own Priority, Size or Work type
line names; an input value that differs from that line is printed and the input still wins.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "scripts"))
import board_mirror  # noqa: E402
from check_story_format import PRIORITY, SIZE, WORK_TYPE, field  # noqa: E402  the format check's reader of a story's own fields line
from lib import gh_budget  # noqa: E402

CHUNK = 15


class Held(RuntimeError):
    """A hold or the hourly write cap stopped the call before gh ran, so the work waits for a later run."""


def load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def normalize(data, cfg):
    """Validate a portable, human-readable request before it reaches the shared queue."""
    if not isinstance(data, dict) or not isinstance(data.get("issues"), list) or not data["issues"]:
        raise ValueError("input must contain a non-empty issues list")
    fields = cfg.get("fields", {})
    result = []
    for issue in data["issues"]:
        if not isinstance(issue, dict) or not isinstance(issue.get("number"), int) or issue["number"] < 1:
            raise ValueError("each issue needs a positive integer number")
        requested = issue.get("fields")
        if not isinstance(requested, dict) or not requested:
            raise ValueError(f"#{issue['number']} needs at least one field")
        values = {}
        for field, value in requested.items():
            options = fields.get(field, {}).get("options", {})
            if value not in options:
                raise ValueError(f"#{issue['number']}: {field}={value!r} is not in the config")
            values[field] = value
        result.append({"number": issue["number"], "fields": values})
    return result


def with_queue(fn):
    home = gh_budget.home()
    home.mkdir(parents=True, exist_ok=True)
    path = home / "gh-project-queue.json"
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.seek(0)
            try:
                queue = json.load(fh) or []
            except ValueError:
                fh.seek(0)
                damaged = fh.read()
                queue = []
                if damaged.strip():  # an empty file is a new queue
                    (home / "gh-project-queue.json.bad").write_text(damaged, encoding="utf-8")
                    print("batch_project: the queue could not be parsed; a copy is kept as gh-project-queue.json.bad", file=sys.stderr)
            result, queue = fn(queue)
            fh.seek(0)
            fh.truncate()
            json.dump(queue, fh, sort_keys=True)
            fh.write("\n")
            return result
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def request(runner, query, write=True):
    """Run one mutation, retrying one transient gateway failure without multiplying writes."""
    why = gh_budget.refusal() or (gh_budget.reserve_write() if write else "")
    if why:
        raise Held(why)
    last = ""
    for _ in range(2):
        done = runner(["api", "graphql", "-f", f"query={query}"])
        last = (done.stderr or done.stdout or "gh api failed").strip()
        if done.returncode == 0:
            return json.loads(done.stdout)
        if "502" not in last:
            break
    if gh_budget.is_limit(last):
        gh_budget.note_limit(who="batch_project")
    raise RuntimeError(last)


def discovery(cfg, issues, runner):
    """Return each issue's card ID in this project (None when it has none), the numbers whose card is archived,
    each issue's node ID, and each issue's body."""
    selection = "id body projectItems(first:50){nodes{id isArchived project{id}}}"
    aliases = " ".join(f"i{n}:issue(number:{issue['number']}){{{selection}}}"
                       for n, issue in enumerate(issues))
    query = f"query{{repository(owner:\"{cfg['repoOwner']}\",name:\"{cfg['repoName']}\"){{{aliases}}}}}"
    data = request(runner, query, write=False)["data"]["repository"]
    found, archived, ids, bodies = {}, set(), {}, {}
    for n, issue in enumerate(issues):
        ids[issue["number"]] = data[f"i{n}"]["id"]
        bodies[issue["number"]] = data[f"i{n}"]["body"]
        nodes = data[f"i{n}"]["projectItems"]["nodes"]
        node = next((node for node in nodes if node["project"]["id"] == cfg["projectId"]), None)
        found[issue["number"]] = node["id"] if node else None
        if node and node["isArchived"]:
            archived.add(issue["number"])
    return found, archived, ids, bodies


# The config field, the label on a story's fields line ("Priority: P1. Size: S. Work type: Story.") and the pattern that reads its value.
LABELS = {"priority": ("Priority", PRIORITY), "size": ("Size", SIZE), "workType": ("Work type", WORK_TYPE)}


def mutation_add(project, numbers):
    bits = " ".join(f"a{n}:addProjectV2ItemById(input:{{projectId:\"{project}\",contentId:\"{content}\"}})"
                    f"{{item{{id}}}}" for n, content in numbers)
    return f"mutation{{{bits}}}"


def mutation_updates(cfg, updates):
    bits = []
    for n, (item, field, value) in enumerate(updates):
        bits.append(f"u{n}:updateProjectV2ItemFieldValue(input:{{projectId:\"{cfg['projectId']}\",itemId:\"{item}\","
                    f"fieldId:\"{cfg['fields'][field]['id']}\",value:{{singleSelectOptionId:\"{cfg['fields'][field]['options'][value]}\"}}}})"
                    "{projectV2Item{id}}")
    return f"mutation{{{' '.join(bits)}}}"


# GitHub's answer when a number is no issue in the repo, its card is archived, or a field or card ID no longer exists
# in the Project, which no retry changes.
PERMANENT = re.compile(r"Could not resolve to an? (Issue|PullRequest)|Could not resolve to a node with the global id|"
                       r"NOT_FOUND|The item is archived and cannot be updated")


def unsent(issues, sent, dropped):
    """What is still owed: each issue's fields GitHub has not accepted, leaving out the issues already dropped."""
    rest = []
    for issue in issues:
        if issue["number"] in dropped:
            continue
        fields = {field: value for field, value in issue["fields"].items() if (issue["number"], field) not in sent}
        if fields:
            rest.append({"number": issue["number"], "fields": fields})
    return rest


def drain(cfg, issues, runner, sent, dropped, err):
    """Send the issues' fields and return how many issues it sent. An archived card goes into dropped before any write,
    and each (number, field) GitHub accepts goes into sent so a later send leaves it out."""
    item_ids, archived, ids, bodies = discovery(cfg, issues, runner)
    for issue in issues:
        if issue["number"] in archived:
            dropped[issue["number"]] = f"#{issue['number']}: its card is archived, so it cannot be changed"
    issues = [issue for issue in issues if issue["number"] not in archived]
    missing = [issue for issue in issues if not item_ids[issue["number"]]]
    if missing:
        content = [(n, ids[issue["number"]]) for n, issue in enumerate(missing)]
        added = request(runner, mutation_add(cfg["projectId"], content))["data"]
        for n, issue in enumerate(missing):
            item_ids[issue["number"]] = added[f"a{n}"]["item"]["id"]
    pending = []
    for issue in issues:
        number, given = issue["number"], issue["fields"]
        read = {name: field(pattern, bodies[number] + " ") for name, (_, pattern) in LABELS.items()}
        said = {name: found.group(1) for name, found in read.items() if found}
        for name, value in said.items():
            if name in given and given[name] != value:
                print(f"batch_project: #{number}: {LABELS[name][0]} is set to {given[name]}, "
                      f"but the body still says {value}", file=err)
        options = {name: cfg["fields"].get(name, {}).get("options", {}) for name in said}
        # the blank fields the body's line names, then the input, which wins
        filled = {name: value for name, value in said.items() if value in options[name]}
        wanted = {**filled, **given}
        pending += [(number, item_ids[number], name, value) for name, value in wanted.items()
                    if (number, name) not in sent]
    for start in range(0, len(pending), CHUNK):
        chunk = pending[start:start + CHUNK]
        # shortcut: a refused update may apply some of its fields, which the fallback then resends; upgrade once GitHub reports per-field results
        request(runner, mutation_updates(cfg, [(item, field, value) for _, item, field, value in chunk]))
        sent.update((number, field) for number, _, field, _ in chunk)
    return len(issues)


def run_gh(args):
    try:
        return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        # A failed result keeps the work queued through the usual path in send().
        return subprocess.CompletedProcess(args, 1, "", "gh timed out after 120 seconds")


def merge_issues(issues):
    """One card per issue even when separate agents queued complementary fields."""
    merged = {}
    for issue in issues:
        merged.setdefault(issue["number"], {"number": issue["number"], "fields": {}})["fields"].update(issue["fields"])
    return list(merged.values())


def send(cfg, runner, err=sys.stderr, queue=None):
    """Send this project's queued jobs and rewrite the queue without the ones GitHub accepted or that can never succeed.
    Returns ((count, updates) or the error that keeps the work queued for a later run, dropped lines)."""
    if queue is None: return with_queue(lambda q: send(cfg, runner, err, q))
    matching = [item for item in queue if item["cfg"]["projectId"] == cfg["projectId"]]
    other = [item for item in queue if item not in matching]
    merged = merge_issues([issue for item in matching for issue in item["issues"]])
    sent, dropped = set(), {}  # sent holds the (number, field) pairs GitHub accepted; dropped maps a number to its line

    def keep(issues):
        rest = unsent(issues, sent, dropped)
        return other + ([{"cfg": cfg, "issues": rest}] if rest else [])

    try:
        count = drain(cfg, merged, runner, sent, dropped, err)
    except (RuntimeError, KeyError, TypeError) as exc:
        # A rate limit or hold keeps the work for a later run.
        if isinstance(exc, Held) or (isinstance(exc, RuntimeError) and gh_budget.is_limit(str(exc))):
            return ((exc, list(dropped.values())), keep(merged))
        print(f"batch_project: grouped send failed: {' '.join(str(exc).split())}; applying each issue alone", file=err)
        # Apply each issue alone. Only a failure that would repeat on every run, a number that is no issue or a
        # field the config no longer has, leaves the queue; any other error keeps the issue for the next run.
        count, kept = 0, []
        for i, issue in enumerate(merged):
            try:
                count += drain(cfg, [issue], runner, sent, dropped, err)
            except (KeyError, TypeError) as one:
                dropped[issue["number"]] = f"#{issue['number']}: the config has no {one}"
            except RuntimeError as one:
                if isinstance(one, Held) or gh_budget.is_limit(str(one)):
                    return ((one, list(dropped.values())), keep(kept + merged[i:]))
                if PERMANENT.search(str(one)):
                    # shortcut: a dead field drops the issue's other fields too, upgrade once GitHub names the failing field
                    dropped[issue["number"]] = f"#{issue['number']}: {' '.join(str(one).split())}"
                else:
                    kept.append(issue)
                    print(f"batch_project: kept #{issue['number']} queued after: {one}", file=err)
        return ((count, len(sent)), list(dropped.values())), keep(kept)
    return ((count, len(sent)), list(dropped.values())), other


def report(result, out, err):
    """Print what a send did, its dropped lines, and return its exit code."""
    outcome, dropped = result
    for line in dropped:
        print(f"batch_project: dropped {line}; it cannot succeed, so it left the queue", file=err)
    if isinstance(outcome, RuntimeError):
        print(f"batch_project: {outcome}; rate-limited work stays queued", file=err)
        return 1
    count, updates = outcome
    board_mirror.invalidate()  # the board changed, so the shared item list is stale
    print(f"batch_project: applied {updates} field update(s) across {count} queued issue(s)", file=out)
    return 1 if dropped else 0


def replay(runner=run_gh, out=sys.stdout, err=sys.stderr):
    """The gh-replay job's share of the queue: once no hold is on, send every project's queued jobs as main does.
    A hold leaves them queued without a call. Returns the exit code."""
    if gh_budget.refusal():
        return 0
    configs = with_queue(lambda queue: (list({item["cfg"]["projectId"]: item["cfg"] for item in queue}.values()), queue))
    return max([report(send(cfg, runner, err), out, err) for cfg in configs], default=0)


def main(argv=None, runner=run_gh, out=sys.stdout, err=sys.stderr):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--input", required=True, help="JSON file, or - for stdin, containing issue numbers and named fields")
    args = parser.parse_args(argv)
    try:
        cfg = load(args.config)
        data = json.load(sys.stdin) if args.input == "-" else load(args.input)
        issues = normalize(data, cfg)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"batch_project: invalid input: {exc}", file=err)
        return 2
    job = {"cfg": cfg, "issues": issues}
    with_queue(lambda queue: (None, queue + [job]))
    hold = gh_budget.refusal()
    if hold:
        print(f"batch_project: queued {len(issues)} issue(s); {hold}", file=out)
        return 0
    return report(send(cfg, runner, err), out, err)


if __name__ == "__main__":
    raise SystemExit(main())
