"""What drain, dispatch and filing read from a story: its Size and Priority, its Files area, the filing fit check, the
repeated-blocker report and the issues filed over REST. Standard library only."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from lib import agent_loop, failure_log, gh_budget, gitfiles, open_issues
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG, OC_ROOT, backlog_config

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))


SECURITY = re.compile(r"secret|credential|leak|vulnerab|security|data loss|lose data|lost data", re.I)
DEFECT = re.compile(r"\b(bug|broken|fails?|failing|crash|regress\w*|wrong)\b", re.I)
SIZES = ((500, "XS"), (1000, "S"), (2000, "M"), (4000, "L"))
SIZE_LINE = open_issues.SIZE_LINE  # the Size a body states, one pattern for intake, drain and the board read
FIELDS_LINE = open_issues.FIELDS_LINE  # a story's own fields line, shared with the drain's epic check


def priority_of(story):
    """The Priority the board reads from the story (its Priority line, bold or not, else a label), else P0 for security and data loss, P1 for a defect, P2 for the rest."""
    if board := open_issues.priority(story):
        return board
    text = f"{story.get('title') or ''}\n{story.get('body') or ''}"
    return "P0" if SECURITY.search(text) else "P1" if DEFECT.search(text) else "P2"


def size_of(story):
    """The Size the fields line states, else the first one the body states, else one by the length of its body."""
    if m := open_issues.size_match(story):
        return m.group(1)
    return next((name for limit, name in SIZES if len(story.get("body") or "") < limit), "XL")


def guard_exists(gate: str) -> bool:
    """False when `gate` names a guard hook (`x_guard`, `x-guard`) that scripts/hooks no longer holds. Any other gate name stands."""
    if not re.fullmatch(r"[\w-]+[_-]guard", gate):
        return True
    want = gate.replace("-", "_")
    return any(p.stem.replace("-", "_") == want for p in (OC_ROOT / "scripts" / "hooks").glob("*.py"))


def repeated_blockers(repeats=None) -> list[str]:
    """One report line for each blocker the failure log holds 3 or more times, from a guard the tree still has, whose latest block is under 24 hours old. It files and edits nothing."""
    repeats = failure_log.repeated() if repeats is None else repeats
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")  # stamps of one format compare as text
    return [f"{gate}: {reason}"[:100] + f" blocked {len(times)} times, latest {times[-1]}"
            for (gate, reason), times in sorted(repeats.items()) if guard_exists(gate) and times[-1] >= cutoff]


AREA = re.compile(r"^\W*Files area:[\s*:]*(.+)$", re.I | re.M)  # the separator skips spaces and bold marks, never a leading dot
CREATES = re.compile(r"^\W*Creates:[\s*:]*(.+)$", re.I | re.M)
BLOCKED_BY = re.compile(r"^[ \t*-]*Blocked by:[ \t*]*(.*)$", re.I | re.M)  # the one reader of the Blocked by line, shared with the drain and the format check
ISSUE_REF = re.compile(r"((?:[\w.-]+/[\w.-]+)?)#(\d+)")  # (owner/repo or "", number)
# the one reader of the Repairs line: the story that introduced the fault a repair fixes, or none found, with why
REPAIRS_LINE = re.compile(r"^[ \t*-]*Repairs:[ \t*]*(?:(?:[\w.-]+/[\w.-]+)?#\d+\b|none found,?\s+because\s+\w)", re.I | re.M)
REPAIRS_NUMBER = re.compile(r"^[ \t*-]*Repairs:[ \t*]*(?:[\w.-]+/[\w.-]+)?#(\d+)\b", re.I | re.M)


def named_blockers(body: str, slug: str) -> set[int]:
    """The same-repo stories a body's Blocked by line names. A line that begins with none, or a number in another repo, names none."""
    return {int(n) for line in BLOCKED_BY.findall(body) if not line.lower().startswith("none")
            for repo, n in ISSUE_REF.findall(line) if repo.lower() in ("", slug.lower())}


def blocker_edit(body: str, slug: str, drop: int = 0, add: int = 0) -> tuple[str, str, str]:
    """(body, old, new) with `#drop` off the Blocked by line and `#add` on it, else three ''.
    shortcut: a line keeps its story numbers only, so prose is dropped; upgrade if a groom must."""
    line = BLOCKED_BY.search(body)
    if not line:
        return "", "", ""
    old = line.group(1).strip()
    refs = list(ISSUE_REF.finditer(old))

    def same(ref) -> bool:
        return ref.group(1).lower() in ("", slug.lower())
    if not refs and not old.lower().startswith("none"):
        return "", "", ""
    kept = [ref.group(0) for ref in refs if not (same(ref) and int(ref.group(2)) == drop)]
    if add and add not in {int(ref.group(2)) for ref in refs if same(ref)}:
        kept.append(f"#{add}")
    new = ", ".join(kept) + "." if kept else "none."
    return body[:line.start(1)] + new + body[line.end(1):], old, new


def repairs(body: str) -> list[int]:
    """The story numbers the body's Repairs line names: [] for `Repairs: none found, because ...` and for a body with no such line."""
    return [int(n) for n in REPAIRS_NUMBER.findall(body or "")]


def is_rewrite(body: str) -> bool:
    """True when the story body has a `Rewrite:` line: a whole-area rewrite."""
    return bool(re.search(r"^Rewrite:", body or "", re.M))


ASK_TEXT = re.compile(r"\bAs (?:the|an?)\s.*?\bI want\s+(.*?)(?=,?\s*\bso that\b|\n\s*\n|\Z)", re.I | re.S)
# shortcut: word lists, so other words ("delete", "drop") pass, and a sentence ending "tries to remove tests" or "when its
# tests are removed" is refused; tighten them when either is filed. The code noun is the verb's object or subject, so a bug
# where code removes something else passes.
CODE_NOUN = r"(?:code|modules?|scripts?|functions?|helpers?|commands?|hooks?|features?|tests?|docs?|lines|duplicat\w*)\b"
OBJECT = r"(?:\s+(?!(?:before|after|when|while|if|because|from|until|unless|that|which)\b)[\w'-]+,?){0,4}?\s+" + CODE_NOUN
NOUN_ENDS = r"(?=\s*(?:$|[,.;:]|(?:and|down|from|in|into|to|with)\b))"  # so "test" in "test worktrees" is not the noun
SHRINK = re.compile(
    # leading: "Remove the dead helpers", "Removing the dead helpers", "Tests: consolidation of the test helpers"
    r"^(?:[\w-]+:\s*)?(?:to\s+)?(?:remov(?:es?|ing|al\s+of)|cut(?:s|ting)?|shrink(?:s|ing)?|merg(?:es?|ing)|rewrit(?:es?|ing)"
    r"|consolidat(?:es?|ing|ion\s+of))\b" + OBJECT
    # asked of someone: "OliverCode to remove the unused commands"
    + r"|\bto\s+(?:remove|cut|shrink|merge|consolidate|rewrite)\b" + OBJECT + NOUN_ENDS
    # the result: "unused features are removed", "the dead code to be removed", "the drain module to shrink"
    + r"|\b" + CODE_NOUN + r"(?:\s+files)?(?:\s+(?:should|must|can|will|to))?(?:\s+(?:are|is|be|being|gets?))?(?:\s+\w+ly)?"
    r"\s+(?:removed|cut|merged|consolidated|rewritten|shrunk|shrinks?)" + NOUN_ENDS, re.I)


def shrinks(title: str, body: str) -> bool:
    """True when the story has a `Rewrite:` line, or its title or ask says it shrinks or removes code (#2861)."""
    ask = ASK_TEXT.search((body or "").replace("*", ""))
    return is_rewrite(body) or any(SHRINK.search(text.strip()) for text in (title, ask.group(1) if ask else ""))


def read_entry(word: str) -> str:
    """One Files area entry as written: marks stripped from both ends, a period only from the end, so .env.example keeps its dot."""
    return word.lstrip("`,;*()[]").rstrip("`,;*()[].")


def _tokens(text: str) -> list[str]:
    """The entries in a Files area, Removes or Creates line. A path in backticks is one entry even when it holds spaces;
    outside backticks, commas, semicolons and spaces split entries, but not in quotes."""
    out = []
    for part in re.split(r"(`[^`]*`)", text):
        if len(part) > 1 and part.startswith("`") and part.endswith("`"):
            out.extend(e for e in [read_entry(part[1:-1].strip())] if e)
        else:
            found = re.findall(r'(?:[^,;\s"]|"[^"]*")+', part)
            out.extend(e for e in map(read_entry, found) if e)
    return out


def _listed(line: re.Pattern, body: str) -> list[str]:
    m = line.search(body or "")
    return _tokens(m.group(1)) if m else []


def files_area(body: str) -> list[str]:
    """The paths on the story's `Files area:` line, or [] when it has none."""
    return _listed(AREA, body)


def folders(area: list[str], root) -> list[str]:
    """The Files area entries that name a folder: a path ending in "/" or a folder under root. One overlaps every story inside it."""
    return [p for p in area if p.endswith("/") or (root is not None and (Path(root) / p).is_dir())]


def creates(body: str) -> list[str]:
    """The paths on the story's `Creates:` line, the new files it adds, or [] when it has none."""
    return _listed(CREATES, body)


def overlaps(a: list[str], b: list[str]) -> bool:
    """True when the two areas share a file, or one names a folder that holds the other's file."""
    return any(x == y or x.rstrip("/") + "/" == y[:len(x.rstrip("/")) + 1] or y.rstrip("/") + "/" == x[:len(y.rstrip("/")) + 1] for x in a for y in b)


def in_area(path: str, area: list[str]) -> bool:
    """True when the path is inside the area or is any test file (test_*.py). A module's test often has
    another name (cmd_status.py is tested in test_status.py) or covers a neighbour, so refusing it threw away finished builds.
    The landing's weakened-test check still guards every test file."""
    name = Path(path).name
    return overlaps([path], area) or (name.startswith("test_") and name.endswith(".py"))


def models(story: dict, session: str = "") -> tuple[str, str, str]:
    """(builder model, reader model, the rule that chose the builder) a story starts on: the builder is the one agent_loop starts with,
    after a restart escalation, and the reader is never weaker than Sonnet. The brief and the status line name all three, so they say what the runner does."""
    base, why = agent_loop.route(size_of(story), story.get("labels") or (), files_area(story.get("body") or ""), priority_of(story),
                                 is_rewrite(story.get("body")))
    builder = agent_loop.restart_model(session, base)
    if builder != base:
        why += "; a restart escalated it one level"
    return builder, agent_loop.reader_for(builder), why


def open_stories(slug):
    """{number: {number, title, body, labels: [names]}} of the repo's open issues, over REST. A GitHub hold or a failed read raises RuntimeError."""
    opened = open_issues.fetch(slug)
    if opened is None:
        raise RuntimeError(f"GitHub is held or the read failed, so the open issues of {slug} were not read")
    return {o["number"]: {**{k: o[k] for k in ("number", "title", "body")}, "labels": [l["name"] for l in o["labels"]]} for o in opened}


RELATED = re.compile(r"^Related:.*$", re.M)
PATH_LIKE = re.compile(r"[/.]")


def related_to(body, stories):
    """Numbers of the open stories whose Files area shares a file or folder with this body's. A word with no slash or dot is not a path,
    so it never relates two stories. No model call."""
    paths = lambda text: [p for p in files_area(text) if PATH_LIKE.search(p)]  # noqa: E731
    mine = paths(body)
    return sorted(n for n, s in stories.items() if overlaps(mine, paths(s.get("body") or "")))


def landing(root):
    """(branch, ref, note): the branch stories land on (default_branch), the ref the Files area check reads for it and a note when
    that copy may be old. One fetch of the branch runs first, so a file origin gained since the last fetch is seen. The ref is origin's copy,
    else the local branch of that name, else None. The fetch never prompts, since a prompt would hang a filing."""
    branch = agent_loop.default_branch(root)
    fetched = gitfiles.run(root, "fetch", "--quiet", "origin", branch, timeout=60,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).returncode == 0
    origin = f"origin/{branch}"
    if gitfiles.run(root, "rev-parse", "--verify", "-q", f"refs/remotes/{origin}").returncode == 0:
        return branch, origin, "" if fetched else f"the fetch of {branch} failed, so {origin} may be old"
    if gitfiles.run(root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode == 0:
        return branch, branch, ""
    return branch, None, ""


def tracked(root, ref):
    """Every file and folder path on `ref`, or None when git cannot read it."""
    ran = gitfiles.run(root, "ls-tree", "-r", "--name-only", ref)
    if ran.returncode:
        return None
    paths = set()
    for line in ran.stdout.splitlines():
        parts = line.split("/")
        paths.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    return paths


def missing(body, on_ref):
    """The Files area paths that are not on the landing branch's ref and that no Creates line names. A word with no slash or dot is not a path."""
    made = {p.rstrip("/") for p in creates(body)}
    return [p for p in files_area(body) if PATH_LIKE.search(p) and p.rstrip("/") not in on_ref and p.rstrip("/") not in made]


def fit(body, title, stories, root):
    """(the body, the lines to print) at filing, with no model call. Open stories that share a Files area path get one Related line, which
    replaces an earlier one. Each named path not on the landing branch and not created prints with the ref read, after a note when that copy
    may be old, then the map row of each Files area folder and the modules beside each Creates file (#2450). Filing goes on either way."""
    if numbers := related_to(body, stories):
        line = "Related: " + ", ".join(f"#{n}" for n in numbers) + " (Files area overlaps)"
        body = RELATED.sub(line, body) if RELATED.search(body) else body.rstrip("\n") + "\n" + line + "\n"
    from lib import cmd_dispatch  # local import: cmd_dispatch loads the modules that import this one
    seen = [f"{title}: SYSTEM-MAP {r}" for r in cmd_dispatch.map_rows(body, root)] + [f"{title}: module {m}" for m in cmd_dispatch.modules(creates(body), root)]
    branch, ref, note = landing(root)
    on_ref = tracked(root, ref) if ref else None
    if on_ref is None:
        return body, [f"{title}: the Files area check did not run, because the checkout holds no copy of {branch} on origin or locally"] + seen
    return body, [f"{title}: {note}"] * bool(note) + [f"{title}: Files area names {p}, which is not on {ref} and no Creates line names it" for p in missing(body, on_ref)] + seen


def command_fit(argv):
    """`olivercode board fit BODY_FILE --title TITLE --config FILE`: rewrites BODY_FILE with its Related line and prints each
    missing path. It calls no model and returns 0 on a finding too, since the story still files."""
    opts = dict(zip(argv[1::2], argv[2::2]))
    if len(argv) != 5 or argv[0].startswith("--") or set(opts) != {"--title", "--config"}:
        print("Usage: olivercode board fit BODY_FILE --title TITLE --config FILE")
        return 1
    root = Path(opts["--config"]).resolve().parent.parent
    cfg = backlog_config(root)
    slug = f"{cfg['repoOwner']}/{cfg['repoName']}"
    path = Path(argv[0])
    try:
        stories = open_stories(slug)
    except RuntimeError as exc:
        print(f"{opts['--title']}: the Related check did not run ({exc}), so the story files without it")
        return 0
    body, lines = fit(path.read_text(encoding="utf-8"), opts["--title"], stories, root)
    path.write_text(body, encoding="utf-8")
    for line in lines:
        print(line)
    return 0


HOME_FOLDER = re.compile(r"/(?:Users|home)/[^/\s'\"`:]+")
FIX_COMMAND = re.compile(r"\bfix(?: it)?(?: with)?:\s*\S|\b(?:re-?)?run\b[^`]{0,30}`[^`]+`|\brerun\b[^:]{0,30}:\s*\S", re.I)  # a line of output that says how to fix it
FIX_COMMANDS = 10  # the last ones printed, which sit nearest the failure


def signature(kind: str, text: str) -> str:
    """One signature for failures that differ only in a worktree path, hex of 7 or more characters or a number."""
    flat = re.sub(r"\d+", "N", re.sub(r"\b[0-9a-f]{7,}\b", "H", re.sub(r"\S*_worktrees(?:\.noindex)?/\S*", "W", text)))
    return f"{kind}:{hashlib.sha1(flat.encode()).hexdigest()[:12]}"


def engine_checkout(path: Path) -> bool:
    """True for the checkout OliverCode runs from, with or without an origin, and for any other checkout of its repository."""
    return Path(path).resolve() == OC_ROOT or agent_loop.is_engine_repo(path)


def api_json(gh, path: str) -> dict:
    """The JSON object at a REST path, or {} when the read fails."""
    done = gh([path])
    try:
        return json.loads(done.stdout) if done.returncode == 0 else {}
    except ValueError:
        return {}


def failed_ci_run(slug: str, gh, branch: str = "staging", runs: int = 1) -> dict:
    """The newest completed CI run on the branch when the newest `runs` of them all failed, else {}. A failed read is {} too.
    A pull request's run is skipped, since an outsider can start one under the same branch name.
    shortcut: only the 20 newest runs are read, so 20 newer pull request runs read as not failed, page further when that is seen."""
    listed = api_json(gh, f"repos/{slug}/actions/runs?branch={branch}&status=completed&per_page=20").get("workflow_runs") or []
    found = [r for r in listed if r.get("event") not in ("pull_request", "pull_request_target")][:runs]
    return found[0] if len(found) >= runs and all(r.get("conclusion") == "failure" for r in found) else {}


def file_story(slug: str, root: Path, title: str, body: str, gh, status: str = "Ready", fields: dict | None = None) -> int | None:
    """Create the issue over REST and set its card's status (Ready unless told otherwise) and any other FIELDS. Returns its number, or None when it was not created."""
    done = gh(["-X", "POST", f"repos/{slug}/issues", "-f", f"title={title}", "-f", f"body={body}"])
    try:
        n = int(json.loads(done.stdout)["number"]) if done.returncode == 0 else None
    except (ValueError, KeyError, TypeError):
        return None
    if n:
        from lib import cmd_dispatch  # local import: cmd_dispatch loads the modules that import this one
        cfg = backlog_config(root)
        cmd_dispatch.batch_project.with_queue(lambda q: (None, q + [{"cfg": cfg, "issues": [{"number": n, "fields": {"status": status, **(fields or {})}}]}]))
    return n


def gh_api(args, lane: str = ""):
    """One `gh api` call through log_action.gh. A write is recorded in `lane`, else the environment's, and never refused."""
    from log_action import gh  # noqa: PLC0415
    return gh(["api", *args], lane)


def epic_state(slug: str, epic: int, gh=gh_api) -> str:
    """'open' or 'closed' as GitHub reports the epic, 'deleted' on HTTP 404 or 410, else 'unreadable' (a hold or a failed read)."""
    done = gh([f"repos/{slug}/issues/{epic}"])
    if done.returncode:
        return "deleted" if any(code in str(done.stderr or "") for code in ("HTTP 404", "HTTP 410")) else "unreadable"
    try:
        state = json.loads(done.stdout).get("state")
    except (ValueError, AttributeError):
        return "unreadable"
    return state if state in ("open", "closed") else "unreadable"


def refused(slug: str, where: Path, gh, asked: dict) -> bool:
    """True when OliverCode sends no issue or comment to SLUG for checkout WHERE (log_action.write_refusal). ASKED keeps each answer, so
    one run reads a repo once and says why once, on stderr, which the daily job keeps."""
    from log_action import write_refusal  # noqa: PLC0415
    if (slug, where) not in asked:
        asked[slug, where] = why = write_refusal(slug, where, gh)
        if why:
            config = where / (LOCAL_BACKLOG_CONFIG if (where / LOCAL_BACKLOG_CONFIG).is_file() else BACKLOG_CONFIG)
            print(f"No issue or comment is sent to {slug} for {config}: {why}.", file=sys.stderr)
    return bool(asked[slug, where])


def epic_of(where: Path, root: Path, gh=gh_api, *, asked: dict) -> tuple[str, int, str] | None:
    """(repo slug, error epic, state) a story files under: ROOT's own repo, or the origin of the user's OliverCode checkout for a fault in
    OliverCode's code. The state is epic_state's, or 'refused' when nothing may be written there. None when no epic is named."""
    cfg = backlog_config(where)
    epic = cfg.get("errorEpic")
    slug = agent_loop.origin_of(where) if where != root else f"{cfg['repoOwner']}/{cfg['repoName']}"
    if not (slug and isinstance(epic, int)):
        return None
    state = "refused" if refused(slug, where, gh, asked) else epic_state(slug, int(epic), gh)
    return slug, int(epic), state


def runner(row: dict) -> str:
    """Who wrote a run-log row: "drain" when the row has no runner field."""
    return row.get("runner") or "drain"


def story_card(cfg: dict) -> dict:
    """The card fields of a story OliverCode writes with no reader, beside its Ready status. Priority and Size are the caller's."""
    # a field the config lacks would drop the whole card update
    return {"workType": "Story"} if "Story" in cfg.get("fields", {}).get("workType", {}).get("options", {}) else {}


def public_text(text: str, limit: int) -> str:
    """TEXT from a command's output, fit for an issue: a home folder becomes ~, and cmd_status.safe leaves out email addresses and secrets."""
    from lib import cmd_status
    return cmd_status.safe(HOME_FOLDER.sub("~", text.replace(str(Path.home()), "~")), limit)


def covering_base(line: str, issues: list[dict]) -> list[int]:
    """The open stories by the repo's own people that carry a failing base's LINE, or the mark of the story filed for it."""
    from log_action import own_people  # noqa: PLC0415
    mark = signature("base", line)
    return [i["number"] for i in issues if own_people(i) and any(found in f"{i.get('title')}\n{i.get('body')}" for found in (line, mark))]


def file_base_story(root: Path, line: str, output: str, gh, write,
                    named: str) -> tuple[int | None, str]:
    """File the P0 story that fixes a base failing on LINE, written from the validation's OUTPUT with no model call, under ROOT's errorEpic.
    `gh` reads and `write` posts. Returns (its number, "") or (None, why none was filed)."""
    if why := gh_budget.refusal("rest"):
        return None, why
    cfg, asked = backlog_config(root), {}
    found = epic_of(root, root, gh, asked=asked)
    if not found:
        return None, "the backlog config names no errorEpic to file it under"
    slug, epic, state = found
    if state not in ("open", "closed"):
        return None, asked[slug, root] if state == "refused" else f"the errorEpic #{epic} is {state}"
    shown = public_text(line, 600)
    area = f"Files area: {named}\n" if named else ""  # none: the drain's reader names one
    # shortcut: a fix command printed with none of these words is left out, upgrade when a fix story is seen to lack one
    commands = list(dict.fromkeys(public_text(raw, 300) for raw in output.splitlines() if FIX_COMMAND.search(raw)))[-FIX_COMMANDS:]
    body = (f"**As the owner**, I want {root.name}'s default branch to pass its own validation, so that routine stories build again.\n\n"
            "```gherkin\nFeature: The base passes its validation\n  Scenario: The failure is fixed\n"
            "    Given the default branch fails the repo's validation on the failing line below\n"
            "    When the cause is fixed\n"
            "    Then the validation passes\n"
            "    And every test and assertion is kept\n```\n\n"
            "Existing coverage checked: the drain found no open story that carries the failing line. "
            "Second opinion skipped: the drain wrote this from the validation output with no model call.\n\n"
            "Fit: the smallest change that makes the validation pass.\n\n"
            "Repeatable: yes, for each failing line that no open story carries.\n\n"
            "Left out: other cleanup, because only the failure holds routine stories back.\n\n"
            f"Epic: #{epic}\nBlocked by: none.\nPriority: P0. Size: S. Work type: Story.\n{area}\n"
            f"Found by the drain's base check ({signature('base', line)}).\n\n"
            f"The failing line:\n```text\n{shown}\n```\n"
            + ("\nFix commands the output prints:\n```text\n" + "\n".join(commands) + "\n```\n" if commands else ""))
    said = []

    def post(args):
        done = write(args)
        said.append(done.stderr or "")
        return done

    number = file_story(slug, root, f"Fix the failing base of {root.name}: {shown}"[:120], body, post, fields={"priority": "P0", "size": "S", **story_card(cfg)})
    if number:
        return number, ""
    return None, f"GitHub did not create the issue: {public_text(''.join(said), 300) or 'it gave no reason'}"
