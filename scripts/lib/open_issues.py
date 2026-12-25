"""Open stories from gh REST with no model call: the priority, owner-gate and rank rules `olivercode drain` shares.

Priority is the "Priority: P0..P2" line of the issue body, else a label such as P1 or "priority: P1". A story is owner-gated only when a label contains "owner"
(owner-action, owner-gate). A GitHub hold skips the reads.
"""

from __future__ import annotations

import re

from lib import outsiders

BODY_PRIORITY = re.compile(r"^\s*(?:\*\*)?Priority:?(?:\*\*)?\s*(P[0-9])\b", re.IGNORECASE | re.MULTILINE)
LABEL_PRIORITY = re.compile(r"^(?:priority\W*)?(P[0-9])$", re.IGNORECASE)
SIZE_LINE = re.compile(r"Size:\s*(XS|S|M|L|XL)\b")  # the Size the body states; no length guess here, so a story with no Size line is never XS (#1516)
FIELDS_LINE = r"^(?=(?:Priority|Size|Work type):)"  # a story's own fields start their line; a quoted one inside a scenario never stands in


def size_match(issue: dict):
    """The Size match on the issue's own fields line, else the first one anywhere in its body, else None. One
    reader for ranking and intake, so a Size quoted inside a scenario is never read ahead of the real field."""
    body = issue.get("body") or ""
    return re.search(FIELDS_LINE + ".*?" + SIZE_LINE.pattern, body, re.M) or SIZE_LINE.search(body)


def priority(issue: dict) -> str:
    """P0..P9 from the body's Priority line, else a label, else an empty string."""
    found = BODY_PRIORITY.search(issue.get("body") or "")
    if found:
        return found.group(1).upper()
    for label in issue.get("labels") or []:
        match = LABEL_PRIORITY.match(str(label.get("name", "") if isinstance(label, dict) else label).strip())
        if match:
            return match.group(1).upper()
    return ""


def owner_gated(issue: dict) -> bool:
    names = [str(l.get("name", "") if isinstance(l, dict) else l) for l in issue.get("labels") or []]
    return any("owner" in n.lower() for n in names)  # a label marks owner work; prose that describes an owner step never gates a story (#1075)


HELD_LABEL = "held-in-backlog"  # the audit's deletion or merge story, which stays in Backlog until the owner moves it to Ready


def held_in_backlog(issue: dict) -> bool:
    """True when the audit filed the story to delete or merge code, and a heads down pass must leave it in Backlog."""
    return any((l.get("name", "") if isinstance(l, dict) else l) == HELD_LABEL for l in issue.get("labels") or [])


def fetch(slug: str) -> list[dict] | None:
    """Open issues (pull requests left out) through the REST list API, or None on a hold or a failed read."""
    rows = outsiders.rest_rows(f"repos/{slug}/issues?state=open&per_page=100")
    return None if rows is None else [r for r in rows if "pull_request" not in r]


def rank(issue: dict) -> tuple:
    """P0 first, then every XS story, then the rest; each group by priority, then issue number."""
    found = size_match(issue)
    not_xs = 0 if found and found.group(1) == "XS" else 1
    level = priority(issue) or "P9"
    return (level != "P0", not_xs, level, issue.get("number", 0))
