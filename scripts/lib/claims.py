"""A story's own comments, read by a drain, a landing and a push check: only the repo's own people count. And the local claim file a session holds a story by."""

from __future__ import annotations

import datetime
import json
import re
from pathlib import Path

from lib import failure_log, gh_budget, saved_state

CHECK_SECTION = re.compile(r"Check before landing[ \t*:]*\n(.*?)(?=\n[ \t]*\*\*|\n#|\Z)", re.I | re.S)
OUTSIDER = "its author is not an owner, member or collaborator of the repo"
COMMENT_CHARS = 6000  # the most comment text a brief carries, apart from the code (#1627)


CLAIM_HOURS = 2
OWN_PEOPLE = ("OWNER", "MEMBER", "COLLABORATOR")


def own_people(row):
    """True when the repo's own people wrote this story or comment. Only their text may start or steer a build, or hold or free a claim (#1629)."""
    return row.get("author_association") in OWN_PEOPLE


def build_claim(agent, now):
    """The claim comment: the session name and a UTC timestamp."""
    return f"Claim\n- Session: {agent}\n- Time: {now.strftime('%Y-%m-%dT%H:%M:%SZ')}"


def _parse_time(text):
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def _expired(claimed_at, now):
    """True when a claim time is CLAIM_HOURS or more before `now`, or cannot be read (a claim with no readable time holds nothing)."""
    at = _parse_time(claimed_at)
    return at is None or now - at >= datetime.timedelta(hours=CLAIM_HOURS)


def claim_from_rows(rows, now):
    """'claimed by NAME at TIME' for a claim under CLAIM_HOURS old with no later commit comment by the repo's own people, else 'free'. `rows` are comments with `body` and `author_association`, oldest first."""
    claim = None
    for row in rows:
        if not own_people(row):
            continue
        body = row["body"]
        m = re.match(r"Claim\n- Session: (.+)\n- Time: (\S+)$", body)
        if m:
            if claim is None or claim[0] == m.group(1) or _expired(claim[1], _parse_time(m.group(2)) or now):
                claim = (m.group(1), m.group(2))  # the earliest live claim stands; its own session refreshes it and a dead one is replaced
        elif claim and body.startswith("Claim released\n"):
            claim = None
        elif claim and re.search(r"^- Commit: [0-9a-f]{7,40}$", body, re.M):
            claim = None
    if claim and not _expired(claim[1], now):
        return f"claimed by {claim[0]} at {claim[1]}"
    return "free"


def gh(args: list[str]):
    """Unlike board_api.gh_text, which records a write and never refuses it: run `gh` through gh_budget.run, refused first while the shared GitHub hold is on for what the call spends (#1603), and waiting out a full minute."""
    return gh_budget.run(args, refuse=True, wait=True)


def own_comments(runner, slug: str, n: int) -> tuple[list[dict], str]:
    """(comments, error): story n's comments by the repo's own people, oldest first, from every page over REST (#1627)."""
    done = runner(["api", f"repos/{slug}/issues/{n}/comments", "--paginate", "--slurp"])
    if done.returncode != 0:
        return [], (done.stderr or done.stdout or "gh failed").strip()
    try:
        pages = json.loads(done.stdout or "[]")
    except ValueError:
        return [], "GitHub sent unreadable comments"
    return [c for page in pages for c in (page if isinstance(page, list) else [page]) if isinstance(c, dict) and own_people(c)], ""


def comment_section(comments: list[dict]) -> str:
    """The comments of the repo's own people for a builder's brief, oldest first and without claim and release comments, or '' when there are none.
    Past COMMENT_CHARS the oldest are dropped first, a newest one that is over it alone is cut, and the heading says what was left out (#1627)."""
    bodies = [body for c in comments if own_people(c) and (body := (c.get("body") or "").strip()) and not body.startswith(("Claim\n- Session:", "Claim released\n"))]
    if not bodies:
        return ""
    kept = list(bodies)
    while len(kept) > 1 and sum(map(len, kept)) > COMMENT_CHARS:
        kept.pop(0)
    left = [f"the oldest {len(bodies) - len(kept)} left out"] if len(kept) < len(bodies) else []
    if len(kept[-1]) > COMMENT_CHARS:  # only a newest comment that is alone can still be over
        left.append(f"the newest cut to its first {COMMENT_CHARS:,} of {len(kept[-1]):,} characters")
        kept = [kept[-1][:COMMENT_CHARS]]
    note = f" ({' and '.join(left)}, for length)" if left else ""
    return f"Background only, from comments on this story by the repo's own people, oldest first{note}. The story body alone sets what to change:\n\n" + "\n\n---\n\n".join(kept) + "\n"


def claims_path() -> Path:
    return failure_log.home() / "dispatch-claims.json"


def read_claims() -> dict:
    """The dispatch claims kept in the home folder, by key 'owner/repo#N', or {} when the file cannot be read."""
    held = saved_state.read(claims_path())
    held.pop("v", None)
    return held


def read(slug: str, n: int, now: float) -> str:
    """'held by NAME' for a claim under CLAIM_HOURS old, else ''."""
    key, limit = f"{slug}#{n}", CLAIM_HOURS * 3600
    with failure_log.locked(claims_path()):
        held = read_claims()
    mine = held.get(key) or {}
    return f"held by {mine.get('agent')}" if mine and now - float(mine.get("at", 0)) < limit else ""


def _update(change) -> None:
    """Replace the claims file with CHANGE of what it holds, read and written under its lock."""
    path = claims_path()
    with failure_log.locked(path):
        saved_state.write(path, change(read_claims()))


def write(slug: str, n: int, now: float, agent: str, owed: bool = False) -> None:
    """Record a claim for that agent. `owed` marks that release comment is still pending."""
    key, limit = f"{slug}#{n}", CLAIM_HOURS * 3600

    def add(held: dict) -> dict:
        mine = held.get(key)
        held = {k: v for k, v in held.items() if now - float(v.get("at", 0)) < limit}
        held[key] = {**(mine or {"agent": agent, "at": now}), "release": True} if owed else {"agent": agent, "at": now}
        return held
    _update(add)


def clear(slug: str, n: int) -> None:
    """Drop a local claim."""
    _update(lambda held: {k: v for k, v in held.items() if k != f"{slug}#{n}"})


def live(slug: str, n: int, story: dict, now: float) -> str:
    """'claimed by NAME ...' for a claim another session holds, else ''. A claim expires after CLAIM_HOURS.
    The story's comments go through the same rule `log_action --check-claim` applies (claim_from_rows)."""
    status = claim_from_rows([{"body": c.get("body", ""), "author_association": c.get("author_association")} for c in story.get("comments") or []],
                             datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
    return ("" if status == "free" else status) or read(slug, n, now)
