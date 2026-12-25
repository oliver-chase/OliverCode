#!/usr/bin/env python3
"""Close a story or epic: check its builder entry or sub-issues, then move it to Complete, comment the evidence and close it.

Usage: complete_story.py --story N --config CONFIG --evidence TEXT [--report]
Exits 0 when all three writes succeeded or queued, 1 on a refusal or a failed call, 2 on a usage error.
Each check is in references/project-fields.md ("Complete a story").
"""
import argparse
import io
import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from lib import cli  # noqa: E402

cli.use_newer_python(sys.argv, required=True)  # before the imports below, which fail on an old Python
from lib import board_mirror  # noqa: E402  one name per module, so state is not split
from lib import gh_budget, gitfiles  # noqa: E402
from lib import repo_name_guard  # noqa: E402
from lib import agent_loop  # noqa: E402
from lib import rename_check  # noqa: E402
from lib import claims, placement  # noqa: E402
import board_rest  # noqa: E402
from check_story_format import READBACK_MEASURE  # noqa: E402  the one Measure format the filing check and the readback share
import log_action  # noqa: E402
from board_grooming import parse_action  # noqa: E402  one reader of action comments
from live_check import installed_root, is_olivercode, live_check  # noqa: E402  the done-means-live gate
from log_action import commit_pushed, gh_api, own_people, write_refusal  # noqa: E402  one gh runner, author rule and write rule for the backlog scripts

MOVE = ("mutation($p:ID!,$i:ID!,$f:ID!,$v:String!){updateProjectV2ItemFieldValue(input:{projectId:$p,"
        "itemId:$i,fieldId:$f,value:{singleSelectOptionId:$v}}){projectV2Item{id}} "
        "archiveProjectV2Item(input:{projectId:$p,itemId:$i}){item{id}}}")  # the move and the archive in one call, one write
OPEN_JQ = ".[] | select(.pull_request == null) | {number, body, labels, author_association, sub_issues_summary}"
EPIC_REF = re.compile(r"^[ \t*-]*Epic:[ \t*]*([\w.-]+/[\w.-]+)?#(\d+)", re.I | re.M)  # (owner/repo or "", number) of a story's Epic line
COMMIT = re.compile(r"^\s*-?\s*Commit:\s*([0-9a-f]{7,40})\b", re.M)
CLOSE_MARKER = "Closed by complete_story.py."  # the last line of the evidence comment complete_story.py posts


def builder_commits(bodies):
    """The commits named by the builder entries, in order."""
    found = []
    for body in bodies:
        match = COMMIT.search(body)
        if parse_action(body) == "builder" and match:
            found.append(match.group(1))
    return found


def closed_by_script(comments) -> bool:
    """True when a comment ends with the marker line itself. A quote or a mention of it does not count."""
    return any(c["body"].rstrip().splitlines()[-1:] == [CLOSE_MARKER] for c in comments)


def fetch(repo, story, runner):
    """The bodies of the story's comments by the repo's own people, and its body, read through REST. Raises RuntimeError on a failed read."""
    comments, why = claims.own_comments(lambda a: runner(a[1:]), repo, story)  # drops the `api` word own_comments adds
    if why:
        raise RuntimeError(" ".join(why.split()))  # one line, as call reports a failure
    return [c["body"] for c in comments], call(runner, [f"repos/{repo}/issues/{story}", "--jq", ".body"])


def sub_issues(repo, story, runner):
    """The story's sub-issues, read through REST: empty for a story that is no epic. Raises RuntimeError on a failed read."""
    text = call(runner, ["--paginate", f"repos/{repo}/issues/{story}/sub_issues?per_page=100", "--jq",
                         ".[] | {number, title, state, state_reason, repository_url}"])
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def log_landed_builder(story, root, config, runner=gh_api):
    """Write the builder entry of a story whose commit subject names it on the landing branch, and return True when it was written."""
    base = f"origin/{agent_loop.default_branch(root)}"
    found = gitfiles.run(root, "log", base, "--format=%h %s", "--fixed-strings", f"--grep=(#{story})").stdout.splitlines()
    found = [line.split()[0] for line in found if f"(#{story})" in line.split(maxsplit=1)[-1]]  # the subject only, never the body
    if not found:
        return False
    files = gitfiles.run(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", found[0]).stdout.split()
    quiet = io.StringIO()
    return log_action.main(["--config", str(config), "--story", str(story), "--agent", "claude", "--role", "builder", "--commit", found[0],
                            "--files", str(len(files)), "--result", "Landed; entry written by the close"], runner=runner, out=quiet, err=quiet) == 0


def only_stage_zero(subs):
    """True when every sub-issue is a stage 0, whose later stages are not filed yet."""
    return all(re.match(r"Stage 0 of #\d+:", s.get("title") or "") for s in subs)


def epic_refusal(subs, evidence):
    """Why closed sub-issues do not close an epic that has no builder entry, or None when they do."""
    if only_stage_zero(subs):
        return "its only sub-issue is a stage 0, and its stages are not filed yet"
    if not any(s["state_reason"] == "completed" for s in subs):
        return "it has no builder entry and no sub-issue closed as completed"
    unnamed = [f"#{s['number']}" for s in subs if s["state_reason"] != "completed" and not re.search(rf"#{s['number']}(?!\d)", evidence)]
    if unnamed:
        return f"the evidence does not name {', '.join(unnamed)}, closed as not planned; name each one and say why it was dropped"
    return None


def failed_run(evidence):
    """The first line starting `FAILED (` after `Run output:`, or None: a failed run is never proof."""
    start = RUN_START.search(evidence)
    found = start and FAILED_RUN.search(evidence[start.end():])
    return found.group(1).rstrip() if found else None


RUN_OUTPUT = re.compile(r"^\s*Run output:\s*\S|^\s*Run output:\s*\n\s*\S", re.M)  # the live run of the story's scenario
RUN_START = re.compile(r"^\s*Run output:", re.M)
FAILED_RUN = re.compile(r"^[ \t]*(FAILED \(.*)", re.M)  # the summary line unittest prints for a failed run
NO_RUN_OUTPUT = ("the evidence holds no run output. Run the story's own Gherkin scenario live and add its output after a line "
                 "that starts with `Run output:`")


def call(runner, args):
    done = runner(args)
    if done.returncode != 0:
        raise RuntimeError(" ".join((done.stderr or "gh api failed").split()))  # one line, as each failure is reported
    return done.stdout


def unlanded(story, root):
    """Why branch story/N, here or as last fetched from origin, holds work a close on a report would leave behind, or None."""
    base = f"origin/{agent_loop.default_branch(root)}"
    done = gitfiles.run(root, "rev-list", "--count", "--ignore-missing", f"refs/heads/story/{story}", f"refs/remotes/origin/story/{story}", f"^{base}")
    if done.returncode == 0 and done.stdout.strip() == "0":
        return None
    return f"branch story/{story} is not shown to be free of commits that are not on {base}; land them first"


FINISHED_LANE_KEYS = ("complete", "done")  # a board names its finished lane Complete or Done; check_board_hygiene.py shares this rule


def finished_lane(cfg):
    """(the Status field's id, the id of its finished option) from the config."""
    status = cfg["fields"]["status"]
    options = {k.lower(): v for k, v in status["options"].items()}
    for key in FINISHED_LANE_KEYS:
        if options.get(key):
            return status["id"], options[key]
    raise KeyError("done")


def item_id(cfg, story, runner):
    """The story's project item id, read through REST (the core budget), so only the Status write spends GraphQL."""
    number, owner_name, name = cfg["projectNumber"], cfg["repoOwner"], cfg["repoName"]
    full = f"{owner_name}/{name}".lower()
    read = lambda a: None if (done := runner(a[1:])).returncode else done.stdout
    items = board_rest.project_items(cfg, read)
    if items is not None:
        return next((i["id"] for i in items if i["content"]["number"] == story
                     and (i["content"].get("repository") or full).lower() == full), None)
    # REST could not read the whole board: the one-issue GraphQL lookup costs one call
    query = (f'{{ repository(owner: "{owner_name}", name: "{name}") {{ issue(number: {story}) '
             "{ projectItems(first: 5) { nodes { id project { number } } } } } }")
    data = json.loads(call(runner, ["graphql", "-f", f"query={query}"]))
    issue = ((data.get("data") or {}).get("repository") or {}).get("issue") or {}
    for node in (issue.get("projectItems") or {}).get("nodes") or []:
        if node["project"]["number"] == number:
            return node["id"]
    return None


def reword(evidence, repo):
    """(`evidence` with each name repo_name_guard.others(repo) lists replaced by "another repo", the number replaced),
    so a close never bounces on a name it can fix itself."""
    return repo_name_guard.scrub_count(evidence, repo_name_guard.others(repo))


def main(argv=None, runner=gh_api, out=sys.stdout, err=sys.stderr, pushed=commit_pushed, live=live_check, oc=None):
    p = argparse.ArgumentParser(description="Close a story on its builder entry and its builder commits on origin/main, or an epic on its closed sub-issues.")
    p.add_argument("--story", type=int, required=True)
    p.add_argument("--config", required=True)
    p.add_argument("--evidence", required=True, help="the comment: files touched and what shipped")
    p.add_argument("--report", action="store_true", help="the work was already met: --evidence is the checked report, and no commit is needed")
    args = p.parse_args(argv)
    if not args.evidence.strip():
        print("complete_story: --evidence is empty; name the files touched and what shipped", file=err)
        return 2
    try:
        with open(args.config, encoding="utf-8") as h:
            cfg = json.load(h)
        repo = repo_name_guard.own_repo(cfg)
        finished_lane(cfg)  # a config with no finished lane stops here, before any read
    except (OSError, ValueError, KeyError) as exc:
        print(f"complete_story: cannot read the config: {exc}", file=err)
        return 2
    args.evidence, replaced = reword(args.evidence, repo)
    if replaced:
        print(f"complete_story: reworded {replaced} repo name(s) in the evidence before posting it", file=out)
    return close_story(args, cfg, repo, runner, out, err, pushed, live, oc)


def resolve_story(args, repo, root, runner, out):
    """(bodies, body, subs, builder, None) read through REST, with any builder entry just landed
    folded in; or (None, None, None, None, 1) once a printed line refuses a story with no builder
    entry or an open sub-issue. Raises RuntimeError on a failed read, same as a bare `fetch`."""
    bodies, body = fetch(repo, args.story, runner)
    subs = sub_issues(repo, args.story, runner)
    builder = any(parse_action(b) == "builder" for b in bodies)
    still_open = [f"#{s['number']}" for s in subs if s["state"] != "closed"]
    if still_open:
        print(f"complete_story: #{args.story} not completed: open sub-issue {', '.join(still_open)}; close each one first", file=out)
        return None, None, None, None, 1
    if not builder and not subs and not args.report and log_landed_builder(args.story, root, args.config, runner):
        bodies, body = fetch(repo, args.story, runner)  # the entry the close just wrote counts
        builder = any(parse_action(b) == "builder" for b in bodies)
    if not builder and not subs and not args.report:
        print(f"complete_story: #{args.story} has no builder entry by an owner, member or collaborator; log one with log_action.py --role builder", file=out)
        print(f"complete_story: #{args.story} not completed", file=out)
        return None, None, None, None, 1
    return bodies, body, subs, builder, None


def split_landed(commits, pushed, root, report=False):
    """(why the newest commit blocks a close, the landed commits, the ones that never landed)."""
    unpushed = {c: reason for c in commits if (reason := pushed(c, root))}
    newest = unpushed.get(commits[-1]) if commits and not report else None
    return newest, [c for c in commits if c not in unpushed], list(unpushed)


def story_refusal(args, bodies, body, subs, builder, root, cfg, runner, pushed, live, oc):
    """The reason #story is not finished yet, else (None, the evidence extended by any older
    commits that never landed and any live proof)."""
    if not builder and subs and (reason := epic_refusal(subs, args.evidence)):
        return reason, None
    if line := failed_run(args.evidence):
        return (f"the run output shows a failed run: `{line}`. Fix it, run the scenario again "
                "and pass the new output"), None
    if args.report and (reason := unlanded(args.story, root)):
        return reason, None
    # a story closes only when its newest work reached origin/main or the engine branch; older ones never landed are superseded
    reason, commits, superseded = split_landed(builder_commits(bodies), pushed, root, args.report)
    if reason:
        return reason, None
    if left := rename_check.refusal(body, root):  # a rename closes only once its old name is gone
        return left, None
    gate_from = cfg.get("closeGateFromIssue")
    gated = isinstance(gate_from, int) and not isinstance(gate_from, bool) and args.story >= gate_from
    epic = not builder and subs  # an epic closes on its sub-issues, so it needs no run output line
    if (gated or args.report) and not epic and not RUN_OUTPUT.search(args.evidence):
        return NO_RUN_OUTPUT, None
    evidence = args.evidence
    if superseded:
        evidence = f"{evidence}\n\nSuperseded (never landed): {', '.join(superseded)}."
    if commits and is_olivercode(root):  # done means live: the checkout holds the work first
        reason, proof = live(commits, oc or installed_root())
        if reason:
            return reason, None
        evidence = f"{evidence}\n\n{proof}"
    return None, evidence


def close_story(args, cfg, repo, runner, out, err, pushed, live, oc):
    root = Path(args.config).resolve().parent.parent  # the config sits in <repo>/docs
    try:
        bodies, body, subs, builder, code = resolve_story(args, repo, root, runner, out)
    except (RuntimeError, ValueError) as exc:
        print(f"complete_story: cannot read #{args.story}: {exc}", file=err)
        return 1
    if code is not None:
        return code
    reason, evidence = story_refusal(args, bodies, body, subs, builder, root, cfg, runner,
                                      pushed, live, oc)
    if reason:
        print(f"complete_story: #{args.story} not completed: {reason}", file=out)
        return 1
    if reason := write_refusal(repo, Path(args.config).resolve().parent, runner):
        print(f"complete_story: #{args.story} not completed: {reason}", file=out)
        return 1
    code = close(cfg, args.story, f"#{args.story}", evidence, runner, out, err)
    if code == 0:  # the story stays closed whatever the epic check meets
        close_epics(cfg, root, done=[args.story], runner=runner, out=out, err=err, pushed=pushed, live=live, oc=oc, allowed=True)
        for line in placement.sweep(root, done=args.story):  # last: it may remove `root`
            print(f"complete_story: {line}", file=out)
    return code


def close(cfg, number, name, evidence, runner, out, err):
    """Comment the evidence on issue `number`, close it, then move its card to the finished lane and archive it (a story with no card yet is closed without that write). `name` is how each line
    names the issue. A failed card write joins the shared gh queue, and an archived card is settled. Returns 0 when the issue closed,
    else 1."""
    repo = repo_name_guard.own_repo(cfg)
    status_id, option = finished_lane(cfg)
    evidence = f"{evidence}\n\n{CLOSE_MARKER}"  # the mark check_board_hygiene.py reads to tell this close from an API close
    reason = log_action.name_refusal(evidence, repo)  # the same rule a log entry is refused by, in any repo
    if reason:
        print(f"complete_story: {name}: the evidence was not posted: {reason}", file=err)
        return 1
    try:
        item = item_id(cfg, number, runner)
        if not item:
            state = call(runner, [f"repos/{repo}/issues/{number}", "--jq", '.state + " " + (.state_reason // "")']).strip()
            if state == "closed completed":  # a first close archived the card, so a second one has nothing left to write
                print(f"{name} is already closed", file=out)
                return 0
            # a new story's card is added by GitHub some time after filing, so a fast build can land first; the issue is the record
    except (RuntimeError, ValueError, KeyError) as exc:
        print(f"complete_story: cannot find {name} on the board: {exc}", file=err)
        return 1
    # The comment and the close go through REST first, so a spent GraphQL share never blocks them. The Status field
    # needs GraphQL; when GraphQL is held or limited, that one write waits in the shared gh queue for the reset replay.
    steps = [
        ("evidence comment posted", [f"repos/{repo}/issues/{number}/comments", "-f", f"body={evidence}"]),
        ("issue closed", ["-X", "PATCH", f"repos/{repo}/issues/{number}", "-f", "state=closed"]),
    ]
    for i, (label, call_args) in enumerate(steps):
        try:
            call(runner, call_args)
        except (RuntimeError, ValueError) as exc:
            if gh_budget.is_limit(str(exc)):  # the hold is recorded here, so the drain waits for it before it closes this story again
                gh_budget.note_limit(who="complete_story", resources=("rest",))
            landed = ", ".join(s for s, _ in steps[:i]) or "nothing"
            print(f"complete_story: {name}: {label.split(' ', 1)[0]} write failed ({exc}); already done: {landed}", file=err)
            return 1
    if not item:
        print(f"{name} is commented and closed; it is not on the project board, so no card was moved", file=out)
        return 0
    move = ["graphql", "-f", f"query={MOVE}", "-f", f"p={cfg['projectId']}", "-f", f"i={item}", "-f", f"f={status_id}", "-f", f"v={option}"]
    lane = os.environ.get(gh_budget.LANE_ENV, "")  # a queued write keeps its share for the replay that sends it
    queued = gh_budget.refusal("graphql")
    if not queued:
        try:
            call(runner, move)
            board_mirror.invalidate()  # the Status changed and the card left the board, so the shared board copy is stale
        except (RuntimeError, ValueError) as exc:
            if "The item is archived and cannot be updated" in str(exc):  # GitHub settled the card, as gh_budget._replay reads it
                print(f"{name} is commented and closed; its card was already archived", file=out)
                return 0
            if not gh_budget.is_limit(str(exc)):
                gh_budget.enqueue(["gh", "api", *move], lane=lane)
                print(f"complete_story: {name}: status write failed ({exc}); already done: "
                      "evidence comment posted, issue closed; the card write is queued", file=err)
                return 0
            gh_budget.note_limit(who="complete_story", resources=gh_budget.limit_resources("gh api graphql", str(exc)))
            queued = "GraphQL hit its limit"
    if queued:
        gh_budget.enqueue(["gh", "api", *move], lane=lane)  # the card's Complete status and archive go in one replayed write
        print(f"{name} is commented and closed; its Complete status and archive are queued for the GraphQL reset", file=out)
        return 0
    print(f"{name} is Complete, commented, closed and archived", file=out)
    return 0


def epic_evidence(repo, subs):
    """The close comment of a finished epic: each sub-issue and how it closed."""
    lines = []
    for s in subs:
        away = not (s.get("repository_url") or f"/{repo}").lower().endswith(f"/{repo}".lower())
        reason = s["state_reason"]
        lines.append(f"- #{s['number']}{' of another repo' if away else ''}: closed "
                     + (f"as {reason.replace('_', ' ')}" if reason else "with no reason given"))
    return "\n".join(["Every sub-issue of this epic is closed:", *lines, "",
                      "The epic closed on its sub-issues alone. No epic scenario was run."])


def close_epics(cfg, root, done=(), runner=None, out=None, err=None, pushed=commit_pushed, live=live_check, oc=None, allowed=False):
    """Close each finished epic of the config's repo, checked out at `root`, and return their numbers: docs/RULES.md, "The backlog"
    states the rule. `done` names issues just closed, which GitHub's list may still show as open. It calls no model and never raises on a
    refused read or write: one line names it, and a later check tries again. Before its first close it asks write_refusal, unless the
    caller already did and passes `allowed`."""
    from lib.intake import is_epic  # local imports: only this check needs them
    from lib.open_issues import owner_gated
    runner, err = runner or gh_api, err or sys.stderr
    failures = (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError)
    repo = repo_name_guard.own_repo(cfg)
    try:
        if held := gh_budget.refusal("rest"):
            raise RuntimeError(held)
        text = call(runner, ["--paginate", f"repos/{repo}/issues?state=open&per_page=100", "--jq", OPEN_JQ])
        issues = [json.loads(line) for line in text.splitlines() if line.strip()]
    except failures as exc:
        print(f"complete_story: the epics of {repo} were not checked: {exc}", file=err)
        return []
    named = {i["number"]: {int(n) for slug, n in EPIC_REF.findall(i.get("body") or "") if slug.lower() in ("", repo.lower())} for i in issues}
    epics = [i for i in issues if is_epic(i) and own_people(i) and not owner_gated(i)]
    closed, judged = [], set()
    while True:  # one more pass after each that closed an epic, since that may finish its parent
        before = len(closed)
        for epic in epics:
            number, name = epic["number"], f"{repo}#{epic['number']}"
            gone = {*done, *closed}
            summary = epic.get("sub_issues_summary") or {}
            total = summary.get("total") or 0
            # the list was read once, so its count may trail by the issues closed since: the sub-issue read below settles it
            if number in gone or number in judged or not total or total - (summary.get("completed") or 0) > len(gone) \
                    or any(number in refs for story, refs in named.items() if story not in gone):
                continue
            try:
                subs = sub_issues(repo, number, runner)
                if not subs or any(s["state"] != "closed" for s in subs):
                    continue
                if only_stage_zero(subs):
                    continue  # not judged: the stages filed from its table add sub-issues, and a later pass looks again
                judged.add(number)
                if not any(s["state_reason"] == "completed" for s in subs):
                    print(f"complete_story: {name} stays open: no sub-issue closed as completed", file=err)
                    continue
                bodies, body = fetch(repo, number, runner)
                reason, commits, superseded = split_landed(builder_commits(bodies), pushed, root)  # an epic someone built in keeps the checks of its commits
                reason = reason or rename_check.refusal(body, root)
                evidence = epic_evidence(repo, subs)
                if superseded:
                    evidence = f"{evidence}\n\nSuperseded (never landed): {', '.join(superseded)}."
                if not reason and commits and is_olivercode(root):
                    reason, proof = live(commits, oc or installed_root())
                    evidence = f"{evidence}\n\n{proof}"
                if reason:
                    print(f"complete_story: {name} not completed: {reason}", file=err)
                    continue
                if not allowed and (why := write_refusal(repo, root, runner)):
                    print(f"complete_story: the epics of {repo} were not closed: {why}", file=err)
                    return closed
                allowed = True
                if close(cfg, number, name, evidence, runner, out, err) == 0:
                    closed.append(number)
            except failures as exc:
                judged.add(number)
                print(f"complete_story: {name} was not checked: {exc}", file=err)
        if len(closed) == before:
            return closed


READBACK_MARKER = re.compile(r"^Measure readback:\s*(met|missed)\.\s*$", re.M)  # the last line of a `readback` comment that records a result
READ_SECONDS = 120  # a measure's source runs no longer than this, so a hung command never holds the daily job


def measure_line(body):
    """(kind, source, target, by) of the story's own Measure line ("command" or "file", its own text, the target number and the
    window's end date, "YYYY-MM-DD"), or None when the body carries none."""
    found = READBACK_MEASURE.search(body or "")
    return (found[1].lower(), found[2].strip(), float(found[3]), found[4]) if found else None


def read_source(kind, source, root):
    """The measure's own number, read from `source`: a file under `root`, or a command run there. None when it could not be read."""
    try:
        if kind == "file":
            return float((Path(root) / source).read_text(encoding="utf-8").strip())
        done = subprocess.run(source, shell=True, cwd=root, capture_output=True, text=True, timeout=READ_SECONDS)
        return float(done.stdout.strip()) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def readback_due(repo, runner, listed=(), today=None):
    """(number, body) of each closed story of `repo` whose Measure window has passed and that holds no `met` or `missed` readback
    comment yet. Skips an issue whose own author is not the repo's own people (#3369: a self-closed issue never runs a shell
    command), matching close_epics's own_people gate. A `command` readback runs only when its text is in `listed`, the config's
    `measureCommands`; any other is reported and skipped. Raises RuntimeError on a failed search or comment read."""
    today = today or date.today().isoformat()
    q = f'repo:{repo} is:issue is:closed "Measure:" in:body'
    text = call(runner, ["--paginate", "-X", "GET", "search/issues", "--jq",
                         ".items[] | {number, body, author_association} | @json", "-f", f"q={q}"])
    due = []
    for line in text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        number, body = row["number"], row["body"]
        if not own_people(row):
            continue
        measure = measure_line(body)
        if not measure or measure[3] > today:
            continue
        if measure[0] == "command" and measure[1] not in listed:
            print(f"complete_story: #{number} Measure command `{measure[1]}` is not in measureCommands, so it is not run", file=sys.stderr)
            continue
        comments, why = claims.own_comments(lambda a: runner(a[1:]), repo, number)
        if why:
            raise RuntimeError(" ".join(why.split()))
        if not any(READBACK_MARKER.search(c.get("body") or "") for c in comments):
            due.append((number, body))
    return due


def readback(cfg, number, body, root, runner):
    """Run #number's Measure source at `root`, post the result and return "met", "missed" or "unread". A failed read posts a retry
    note and leaves no marker, so the next day's `readback_due` finds it due again."""
    repo = repo_name_guard.own_repo(cfg)
    kind, source, target, by = measure_line(body)
    value = read_source(kind, source, root)
    if value is None:
        call(runner, [f"repos/{repo}/issues/{number}/comments", "-f",
                      f"body=Measure: the {kind} `{source}` could not be read; retrying tomorrow."])
        return "unread"
    met = value >= target
    comment = (f"Measure: the {kind} `{source}` read {value:g}, target {target:g} by {by}.\n\n"
               f"Measure readback: {'met' if met else 'missed'}.")
    call(runner, [f"repos/{repo}/issues/{number}/comments", "-f", f"body={comment}"])
    return "met" if met else "missed"


if __name__ == "__main__":
    sys.exit(main())
