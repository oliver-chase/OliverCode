"""A story's own comments, read by a drain, a landing and a push check: only the repo's own people count."""

from __future__ import annotations

import json
import sys

from lib.local_config import OC_ROOT

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
import log_action  # noqa: E402


def own_comments(runner, slug: str, n: int) -> tuple[list[dict], str]:
    """(comments, error): story n's comments by the repo's own people, oldest first, from every page over REST (#1627)."""
    done = runner(["api", f"repos/{slug}/issues/{n}/comments", "--paginate", "--slurp"])
    if done.returncode != 0:
        return [], (done.stderr or done.stdout or "gh failed").strip()
    try:
        pages = json.loads(done.stdout or "[]")
    except ValueError:
        return [], "GitHub sent unreadable comments"
    return [c for page in pages for c in (page if isinstance(page, list) else [page]) if isinstance(c, dict) and log_action.own_people(c)], ""
