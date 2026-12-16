"""The run log's kept rows and the text helpers every status, report and intake reader shares, so none of them has to reach up into cmd_status."""
from __future__ import annotations

import os
import re
from pathlib import Path

from lib import failure_log, owner_queue, usage_sessions

CLEAN_STOPS = ("", "end_turn", "completed")  # the stop reasons that end a round without trouble
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def text(value, limit: int | None = 160) -> str:
    """VALUE on one line, cut to LIMIT characters with an ellipsis. A LIMIT of None is no cut."""
    flat = " ".join(str(value or "").split())
    return flat if limit is None or len(flat) <= limit else flat[: limit - 3] + "..."


def safe(value, limit: int | None = 160) -> str:
    """VALUE as text gives it, for text a person or a tool wrote: an email address is left
    out, and so is the whole of a value that looks like it holds a secret. Both are checked
    before the cut, so no part of one slips through."""
    flat = " ".join(str(value or "").split())
    try:
        held = owner_queue.holds_secret(flat)
    except OSError:  # without the patterns a value cannot be checked, so it is withheld and the report still finishes
        return "(left out, since the secret patterns could not be read)"
    if held:
        return "(left out, since it looks like it holds a secret)"
    return text(EMAIL.sub("(email left out)", flat), limit)


def story_rows(lines: list[str]) -> list[dict]:
    """The story and run rows among the run-log LINES."""
    return [row for row in usage_sessions.json_objects(lines) if "check" not in row]


def kept_file_lines(path: Path) -> list[str]:
    """Every line PATH keeps, oldest first: the copies a roll or cut saved in its backups/ folder, then its one backup `<name>.1`, then PATH.
    It creates nothing, and a file that is there and cannot be read raises OSError, so no part of the history goes missing unsaid. When none of them is there,
    PATH's FileNotFoundError stands."""
    folder = path.parent / "backups"
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    older = sorted((n for n in names if re.fullmatch(re.escape(path.name) + r"\.\d+", n)), key=lambda n: int(n.rsplit(".", 1)[1]))
    lines, found = [], False
    for part in [folder / n for n in older] + [path.with_name(path.name + ".1"), path]:
        try:
            lines += part.read_text(encoding="utf-8", errors="replace").splitlines()
            found = True
        except FileNotFoundError:
            pass
    if not found:
        raise FileNotFoundError(str(path))
    return lines


def kept_lines() -> list[str]:
    """Every run-log line this computer keeps, oldest first. A run log that is not there yet reads as no lines."""
    try:
        return kept_file_lines(failure_log.home_path() / "run-log.jsonl")
    except FileNotFoundError:
        return []


def kept_rows() -> list[dict]:
    """The story and run rows of kept_lines, oldest first."""
    return story_rows(kept_lines())


def repo_headings(rows: list[dict]) -> dict[str, str]:
    """For each folder name that a row gives with an origin `slug`, the origin's repo name, so a repo's main checkout folder and drain folder share it."""
    # shortcut: two origins with one repo name share a heading, key on owner/name once one computer builds both
    return {str(r["repo"]): str(r["slug"]).rsplit("/", 1)[-1] for r in rows if r.get("slug") and r.get("repo")}


def tag_repos(rows: list[dict]) -> list[tuple[str, dict]]:
    """Each row with its repo's heading. Its folder is its own `repo`, else the one another row gives its `slug`, else that of its story's latest row that names
    one, and repo_headings turns the folder into the heading."""
    headings = repo_headings(rows)
    named = {r["slug"]: r["repo"] for r in rows if r.get("slug") and r.get("repo")}
    latest, found = {}, []
    for row in rows:
        story, slug = str(row.get("story", "")).removesuffix("-review"), str(row.get("slug") or "")
        repo = row.get("repo") or named.get(slug) or latest.get(story) or slug.rsplit("/", 1)[-1] or "no repo named"
        if row.get("repo"):
            latest[story] = repo
        found.append((headings.get(str(repo), str(repo)), row))
    return found
