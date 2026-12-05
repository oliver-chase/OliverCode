"""Outside activity (#1634): the daily check warns of each recent issue and comment by an author who is not the repo's own people, and of a
comment limit that is ending. It queues nothing, and a warning holds no title, text, link or page address."""

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from lib import gh_budget
from lib.local_config import OC_ROOT

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))

LINK = re.compile(r"https?://|\bwww\.", re.I)


def _since() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rows(path: str, jq: str = ".[]|tojson") -> list | None:
    """The rows of one REST read, or None on a GitHub hold or a failed read."""
    if gh_budget.refusal("rest"):
        return None
    try:
        ran = subprocess.run(["gh", "api", path, "--paginate", "--jq", jq], capture_output=True, text=True, timeout=120)
        # split on newlines only: an outsider's text may hold a Unicode line separator, which splitlines() would break a row at
        return None if ran.returncode else [json.loads(l) for l in ran.stdout.split("\n") if l.strip()]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _issues(slug: str) -> list[dict] | None:
    return _rows(f"repos/{slug}/issues?state=all&since={_since()}&per_page=100")


def comment_limit(slug: str) -> dict | None:
    """The limit on who may comment on a repo, {} when none is set, or None on a GitHub hold or a failed read. It only reads."""
    found = _rows(f"repos/{slug}/interaction-limits", ".|tojson")
    return found[0] if found else None


def _limit(slug: str) -> list[str]:
    """A line when a public repo's limit on who may comment ends within 30 days, or could not be read. It only reads."""
    seen = _rows(f"repos/{slug}", ".visibility|tojson")
    if seen and seen[0] != "public":
        return []
    found = comment_limit(slug) if seen else None
    if found is None:
        return [f"the comment limit of {slug} was not checked: GitHub is held or the read failed"]
    ends = found.get("expires_at")
    if not ends or datetime.fromisoformat(ends.replace("Z", "+00:00")) - datetime.now(timezone.utc) > timedelta(days=30):
        return []
    return [f"the comment limit on {slug} ({found.get('limit')}) ends on {ends[:10]}"]


def warn(boards: list[tuple[str, str]]) -> list[str]:
    """One line for each issue or issue comment made on a board in the last 7 days by an author who is not the repo's own people, and the
    comment limit lines. A line holds no title, text, link or page address, since sessions read the report. A failed read is a line of its own (#1634)."""
    from log_action import own_people  # noqa: PLC0415
    since, lines = _since(), []
    for _, slug in boards:
        issues, comments = _issues(slug), _rows(f"repos/{slug}/issues/comments?since={since}&per_page=100")
        if issues is None or comments is None:
            lines.append(f"the outside check did not run for {slug}: GitHub is held or a read failed")
        found = [("issue", i["number"], i, f"{i.get('title') or ''}\n{i.get('body') or ''}") for i in issues or [] if "pull_request" not in i]
        found += [("comment", c["issue_url"].rsplit("/", 1)[-1], c, c.get("body") or "") for c in comments or []]
        for kind, number, row, text in found:
            who = (row.get("user") or {}).get("login") or "unknown"
            if row["created_at"] >= since and not own_people(row):  # `since` also returns older items that changed
                lines.append(f"outside {kind} on {slug}#{number} by {who}, {'holds a link' if LINK.search(text) else 'holds no link'}")
        lines += _limit(slug)
    return lines
