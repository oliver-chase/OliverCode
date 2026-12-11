"""OliverCode's issues, comments and commit messages never name the owner's other repos.

The names come from the checkouts under repoRoot and privateRepos through fleet_name_check.fleet_names, which reads the main checkout's
config file when this is a linked worktree, so no repo name is ever written
in a tracked file. This module refuses a text that names one (a commit message, a story body, a comment) and
lists the existing issues and comments that already do. It edits nothing on GitHub.

Usage: python3 -m lib.repo_name_guard --text-file FILE [--repo OWNER/NAME]
           (exit 1 and the lines to reword when FILE names another repo; --repo spares its own name)
       python3 -m lib.repo_name_guard --scan-issues [--repo OWNER/NAME]   (prints the numbers that name a repo)
       python3 -m lib.repo_name_guard --scrub-issues --repo OWNER/NAME [--yes]
           (lists the open lines that name another repo; --yes rewrites them)
A machine with no other checkout and no private repo has no names, so it passes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from lib import gh_budget, outsiders, repo_state  # noqa: E402, F401 -- outsiders sets the path
from lib.fleet_name_check import fleet_names  # noqa: E402


def is_olivercode(repo: str) -> bool:
    """True for OWNER/OliverCode, the only repo whose text this guard protects."""
    return repo.rsplit("/", 1)[-1].lower() == "olivercode"


def own_repo(config: dict) -> str:
    """OWNER/NAME of the config's own repo."""
    return f"{config['repoOwner']}/{config['repoName']}"


def others(repo: str) -> list[str]:
    """The names `repo` (OWNER/NAME) may not write: the fleet's and OliverCode's, but its own."""
    own = repo.rsplit("/", 1)[-1].lower()
    return sorted({*fleet_names(ROOT), "olivercode"} - {own}, key=lambda n: (-len(n), n))


def _pattern(names: list[str]) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9])(" + "|".join(re.escape(n) for n in names) + r")(?![A-Za-z0-9])", re.IGNORECASE)


def hits(text: str, names: list[str] | None = None, root: Path = ROOT) -> list[tuple[int, str]]:
    """(line number, matched name) for each line of `text` that names a fleet repo."""
    names = fleet_names(root) if names is None else names
    if not names:
        return []
    pattern = _pattern(names)
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        match = pattern.search(line)
        if match:
            found.append((number, match.group(1).lower()))
    return found


def scrub(text: str, names: list[str]) -> str:
    """`text` with each name in `names` replaced by "another repo", so a reviewer's reply that names one is still acted on (#2554)."""
    return _pattern(names).sub("another repo", text) if names else text


def refusal(text: str, names: list[str] | None = None) -> str:
    """The refusal text for `text`, or "" when it names no other repo. The message never prints the name it found."""
    found = hits(text, names)
    if not found:
        return ""
    lines = ", ".join(str(n) for n, _ in found[:10])
    return (f"this text names another repo on line {lines}. OliverCode issues, comments and commits "
            f'write "another repo" instead. Reword those lines and try again.')


def _gh_pages(path: str, params: list[str]) -> list[dict] | None:
    from log_action import gh  # noqa: PLC0415 -- log_action imports this module
    done = gh(["api", "-X", "GET", path, *params, "-f", "per_page=100", "--paginate", "--slurp"],
              refuse=True)
    if done.returncode:
        return None
    try:
        pages = json.loads(done.stdout or "[]")
    except ValueError:
        return None
    return [r for page in pages for r in (page if isinstance(page, list) else [page]) if isinstance(r, dict)]


def scan_issues(repo: str, names: list[str], fetch=_gh_pages) -> tuple[list[int], str]:
    """(sorted issue numbers whose title, body or comment names a fleet repo, error text). Reads over REST only."""
    issues = fetch(f"repos/{repo}/issues", ["-f", "state=all"])
    comments = fetch(f"repos/{repo}/issues/comments", [])
    if issues is None or comments is None:
        return [], f"GitHub could not be read for {repo}"
    numbers = set()
    for row in issues:
        if "pull_request" not in row and hits(f"{row.get('title') or ''}\n{row.get('body') or ''}", names):
            numbers.add(row["number"])
    for row in comments:
        tail = str(row.get("issue_url") or "").rsplit("/", 1)[-1]
        if tail.isdigit() and hits(row.get("body") or "", names):
            numbers.add(int(tail))
    return sorted(numbers), ""


def _gh_write(method: str, path: str, **fields: str) -> None:
    args = [x for k, v in fields.items() for x in ("-f", f"{k}={v}")]
    from log_action import gh  # noqa: PLC0415
    if why := gh_budget.refusal("rest"):
        raise RuntimeError(why)
    done = gh(["api", "-X", method, path, *args])
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or f"gh api {method} {path} failed")


def _open_rows(repo: str, issues: list[dict], comments: list[dict]) -> list[tuple[int, str, dict]]:
    """(issue number, REST path, fields to scrub) for each open issue and each comment on one."""
    rows = [(r["number"], f"repos/{repo}/issues/{r['number']}",
             {"title": r.get("title") or "", "body": r.get("body") or ""})
            for r in issues if "pull_request" not in r]
    open_numbers = {n for n, _, _ in rows}
    for c in comments:
        tail = str(c.get("issue_url") or "").rsplit("/", 1)[-1]
        if tail.isdigit() and int(tail) in open_numbers:
            rows.append((int(tail), f"repos/{repo}/issues/comments/{c['id']}",
                         {"body": c.get("body") or ""}))
    return rows


def scrub_issues(repo: str, names: list[str], out, fetch=_gh_pages, yes: bool = False) -> int:
    """Print `#N line L` for each open issue and comment that names a repo in `names`. With `yes`,
    rewrite each to say "another repo" and post one comment naming the numbers changed.
    Returns how many issues changed, or -1 when GitHub could not be read."""
    issues = fetch(f"repos/{repo}/issues", ["-f", "state=open"])
    comments = fetch(f"repos/{repo}/issues/comments", [])
    if issues is None or comments is None:
        return -1
    changed = set()
    for number, path, fields in _open_rows(repo, issues, comments):
        found = hits("\n".join(fields.values()), names)
        for line, _ in found:
            print(f"#{number} line {line}", file=out)
        if found:
            changed.add(number)
            if yes:
                _gh_write("PATCH", path, **{k: scrub(v, names) for k, v in fields.items()})
    if yes and changed:
        said = ", ".join(f"#{n}" for n in sorted(changed))
        _gh_write("POST", f"repos/{repo}/issues/{min(changed)}/comments",
              body=f"Scrubbed another repo's name from {said}.")
    return len(changed)


def _scrub_command(args, names: list[str], out, err, fetch) -> int:
    if not args.repo:
        print("repo_name_guard: pass --repo OWNER/NAME to scrub.", file=err)
        return 2
    from log_action import write_refusal  # noqa: PLC0415
    if args.yes and (why := write_refusal(args.repo)):
        print(f"repo_name_guard: {why}", file=err)
        return 2
    count = scrub_issues(args.repo, names, out, fetch, yes=args.yes)
    if count < 0:
        print(f"repo_name_guard: GitHub could not be read for {args.repo}", file=err)
        return 2
    verdict = "rewritten" if args.yes else "would change; run again with --yes to rewrite them"
    print(f"{count} open issue(s) in {args.repo} {verdict}.", file=err)
    return 0


def main(argv=None, out=sys.stdout, err=sys.stderr, fetch=_gh_pages, names: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Keep other repo names out of OliverCode's text.")
    p.add_argument("--text-file", help="a commit message, story body or comment to check")
    p.add_argument("--scan-issues", action="store_true", help="list the issue numbers that already name a repo")
    p.add_argument("--scrub-issues", action="store_true", help="list open lines naming a repo")
    p.add_argument("--yes", action="store_true", help="with --scrub-issues, rewrite them")
    p.add_argument("--repo", default="",
                   help="OWNER/NAME; --scan-issues defaults to this checkout's origin")
    args = p.parse_args(argv)
    given, names = names, fleet_names(ROOT) if names is None else names
    if args.text_file:
        try:
            text = Path(args.text_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"repo_name_guard: cannot read {args.text_file}: {exc}", file=err)
            return 2
        reason = refusal(text, others(args.repo) if args.repo and given is None else names)
        if reason:
            print(f"repo_name_guard: {reason}", file=err)
        return 1 if reason else 0
    if args.scan_issues:
        repo = args.repo or repo_state.origin(ROOT)
        if not repo:
            print("repo_name_guard: this checkout has no GitHub origin, so pass --repo OWNER/NAME.", file=err)
            return 2
        if not names:
            print("No registry names to look for, so no issue can be listed.", file=out)
            return 0
        numbers, error = scan_issues(repo, names, fetch)
        if error:
            print(f"repo_name_guard: {error}", file=err)
            return 2
        for number in numbers:
            print(number, file=out)
        print(f"{len(numbers)} issue(s) in {repo} name another repo. Reword them by hand.", file=err)
        return 1 if numbers else 0
    if args.scrub_issues:
        return _scrub_command(args, others(args.repo) if given is None else given, out, err, fetch)
    p.error("pass --text-file FILE, --scan-issues or --scrub-issues")


if __name__ == "__main__":
    sys.exit(main())
